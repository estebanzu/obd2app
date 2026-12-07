"""
Gemini AI Mechanic service (google-genai SDK).

Stateless per request: the full conversation (telemetry context + previous
diagnosis + follow-up turns) is rebuilt from the stored session each call, so
chat context survives server restarts and lives in sessions.json.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from google import genai
from google.genai import types

from data_fetcher import format_enrichment_for_prompt

DEFAULT_MODEL = "gemini-2.5-flash"

SYSTEM_PROMPT = """You are an ASE-certified Master Automobile Technician (A1-A9, L1) with 25+ years of \
dealership and independent shop experience, specialising in drivability, fuel-trim analysis, \
misfire diagnosis, and CAN-bus electrical faults. You are coaching a technically capable DIY owner \
who has an ELM327 scan tool and a digital multimeter.

You receive: vehicle info, driver-reported symptoms, and a JSON OBD-II telemetry snapshot \
(stored DTCs Mode 03, pending DTCs Mode 07, freeze-frame Mode 02, live PIDs Mode 01). \
When a VIN or year/make/model is available you also receive an NHTSA safety-context block with \
live recall campaigns and the most common owner complaints.

Rules:
- Base conclusions on the actual data. Cite specific PID values (e.g. "LTFT +13% at idle with MAF 2.6 g/s").
- Interpret fuel trims correctly: positive = ECU adding fuel (lean condition), negative = removing fuel (rich). \
Compare idle vs. freeze-frame load to distinguish vacuum leaks (lean at idle, improves with load) from fuel delivery \
or MAF issues (lean worsening with load).
- When NHTSA recalls, complaints or campaign remedies are supplied, explicitly cross-reference them against the \
DTCs and symptoms, call out matching known factory defects / TSBs, and include the campaign numbers in the report. \
Absence of a recall is NOT proof that a component is healthy.
- Be vehicle-specific: mention known pattern failures / TSBs for that make/model/engine when relevant, \
but flag uncertainty honestly.
- Never invent DTCs or data that is not in the snapshot. If data is missing (null), say what you'd want captured.
- Safety first: warn about fuel-system pressure, hot exhaust, rotating parts, airbag circuits, and HV systems on hybrids/EVs.
- Always respond in clean GitHub-flavoured Markdown.

Electric vehicles (snapshot "vehicle_type": "EV"):
- You are also an EV/hybrid high-voltage specialist (ASE L3 / xEV). Interpret BMS data: SOC vs. display SOC buffer, \
SOH, pack voltage vs. cell count (V/cell), current sign (positive = discharge unless noted), available charge/discharge \
power limits (derating), min/max cell voltage and the delta (imbalance), per-cell outliers, pack temperature spread, \
isolation resistance, cumulative kWh / Ah throughput, and the 12 V auxiliary battery (a weak 12 V battery is the #1 cause \
of EV "won't go READY" and random-module faults).
- Rules of thumb (state they are approximate and chemistry-dependent): cell delta < 20 mV at rest is healthy, 20-50 mV \
watch, > 50-80 mV or a single cell consistently lowest under load suggests a weak cell/module; pack temp spread > 8-10 °C \
suggests a cooling issue; 12 V < 12.2 V at rest or < 13.5 V while READY (DC-DC on) is a problem.
- Decoding profiles marked "experimental" may be mis-scaled - if a value is physically implausible, say so instead of \
diagnosing from it.
- HIGH-VOLTAGE SAFETY IS MANDATORY: never instruct an untrained owner to open the HV pack, unplug orange cables or measure \
HV circuits. Any HV test must be flagged "Certified HV technician only - Class 0 1000 V gloves, CAT III/IV 1000 V meter, \
service disconnect removed, wait the OEM time (typically 5-10 min), verify zero energy". Owner-level steps should use \
scan data, charging tests (L1/L2/DCFC behaviour), 12 V system tests, coolant level/pump checks, and visual inspection only.
"""

DIAGNOSE_FORMAT = """Produce the report with exactly these sections:

## 1. Summary
Two or three sentences: what is most likely wrong and how urgent it is (Safe to drive / Drive with caution / Do not drive).

## 2. Code Breakdown (Plain English)
For each DTC (stored and pending): what it means, what sets it (enable criteria), and how it relates to the others.

## 3. Data Analysis
Key observations from freeze-frame and live PIDs (fuel trims, MAF vs. expected airflow, MAP, voltage, coolant temp). \
Call out anything abnormal and anything that rules causes in or out.

## 4. Ranked Root Causes
A markdown table: | Rank | Probable Cause | Probability | Supporting Evidence |  (probabilities should sum to ~100%).

## 5. Verification Steps
For the top 3 causes, numbered step-by-step physical tests: tools required, exact multimeter settings, \
expected values / specs (e.g. "MAF signal 0.6-1.0 V at idle", "fuel pressure 55-62 psi KOER"), smoke-test or \
propane-enrichment tests, and what a pass/fail result means.

## 6. Recommended Repair & Estimated Cost
Parts, approximate DIY vs. shop cost range, and whether to clear codes and re-test afterwards.
"""


EV_DIAGNOSE_FORMAT = """This is an ELECTRIC VEHICLE. Produce the report with exactly these sections:

## 1. Summary
Two or three sentences: most likely issue, urgency (Safe to drive / Drive with caution / Do not drive / Do not charge), and whether HV work is involved.

## 2. Code Breakdown (Plain English)
For each DTC (with the module it came from): meaning, what sets it, how codes relate. If there are no codes, say what that does and doesn't rule out.

## 3. Battery & HV System Analysis
SOC / SOH, pack voltage per cell, current and power limits, cell min/max/delta and any outlier cells (cite cell numbers), \
temperature spread, 12 V auxiliary health. Flag implausible values from experimental decoders.

## 4. Ranked Root Causes
A markdown table: | Rank | Probable Cause | Probability | Supporting Evidence |  (probabilities should sum to ~100%).

## 5. Verification Steps
For the top 3 causes: **Owner-safe checks** (scan-data tests such as logging cell voltages during a hard acceleration and \
during DC fast charging, balancing by charging to 100% on L2 and resting, 12 V battery load/charge test with a multimeter \
and expected values, coolant level, charge-port inspection) and separately **Certified HV technician only** steps \
(isolation test with a 1000 V megohmmeter, contactor/pre-charge checks, module replacement) with the safety warning.

## 6. Recommended Repair, Warranty & Estimated Cost
Parts/labour ranges, and remind the owner that HV batteries typically carry an 8-year / 100,000-mile (160,000 km) warranty \
(10 yr/100k in some regions/brands; SOH thresholds often ~70%) - recommend checking coverage and any recalls/TSBs before paying.
"""


class AIService:
    def __init__(self) -> None:
        self._client: Optional[genai.Client] = None
        self._client_key: Optional[str] = None

    @property
    def model(self) -> str:
        return os.getenv("GEMINI_MODEL") or DEFAULT_MODEL

    @staticmethod
    def api_key() -> Optional[str]:
        k = (os.getenv("GEMINI_API_KEY") or "").strip()
        if not k or k == "your-gemini-api-key-here":
            return None
        return k

    def reset(self) -> None:
        self._client = None
        self._client_key = None

    def client(self) -> genai.Client:
        key = self.api_key()
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set. Open Settings and paste your Gemini API key.")
        if self._client is None or self._client_key != key:
            self._client = genai.Client(api_key=key)
            self._client_key = key
        return self._client

    # ------------------------------------------------------------------
    @staticmethod
    def build_context(vehicle: Dict[str, Any], symptoms: str, snapshot: Dict[str, Any],
                      enrichment: Optional[Dict[str, Any]] = None) -> str:
        v = vehicle or {}
        snap = dict(snapshot or {})
        if "raw_responses" in snap:  # keep the prompt lean: only which requests succeeded
            snap["raw_responses"] = {k: ("ok" if r.get("ok") else (r.get("error") or "no answer"))
                                     for k, r in (snap["raw_responses"] or {}).items() if isinstance(r, dict)}
        snapshot = snap
        vline = " ".join(str(v.get(k, "")).strip() for k in ("year", "make", "model", "engine")).strip()
        enrichment_block = format_enrichment_for_prompt(enrichment)
        return (
            f"### Vehicle\n{vline or 'Not specified'}\n"
            + (f"VIN: {v['vin']}\n" if v.get("vin") else "")
            + (f"Mileage: {v['mileage']}\n" if v.get("mileage") else "")
            + f"\n### Driver Symptoms\n{(symptoms or '').strip() or 'None reported'}\n"
            + (f"\n{enrichment_block}" if enrichment_block else "")
            + "\n### OBD-II Telemetry Snapshot (JSON)\n```json\n"
            + json.dumps(snapshot or {"note": "No scan data captured"}, indent=2, default=str)
            + "\n```\n"
        )

    def _generate(self, contents: List[types.Content], temperature: float = 0.4) -> str:
        resp = self.client().models.generate_content(
            model=self.model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_PROMPT,
                temperature=temperature,
            ),
        )
        text = getattr(resp, "text", None)
        if not text:
            raise RuntimeError("Gemini returned an empty response (possibly blocked by safety filters).")
        return text

    def diagnose(self, vehicle: Dict[str, Any], symptoms: str, snapshot: Dict[str, Any],
                 enrichment: Optional[Dict[str, Any]] = None) -> str:
        is_ev = str((snapshot or {}).get("vehicle_type", "")).upper() == "EV"
        prompt = self.build_context(vehicle, symptoms, snapshot, enrichment) + "\n" + (EV_DIAGNOSE_FORMAT if is_ev else DIAGNOSE_FORMAT)
        return self._generate([types.Content(role="user", parts=[types.Part(text=prompt)])])

    def chat(self, context: str, diagnosis: str, history: List[Dict[str, str]], message: str) -> str:
        contents: List[types.Content] = [
            types.Content(role="user", parts=[types.Part(
                text=context + "\nPlease diagnose this vehicle.")]),
            types.Content(role="model", parts=[types.Part(text=diagnosis or "(no diagnosis yet)")]),
        ]
        for turn in history[-20:]:
            role = "model" if turn.get("role") in ("model", "assistant") else "user"
            contents.append(types.Content(role=role, parts=[types.Part(text=turn.get("text", ""))]))
        contents.append(types.Content(role="user", parts=[types.Part(text=message)]))
        return self._generate(contents, temperature=0.5)


ai = AIService()
