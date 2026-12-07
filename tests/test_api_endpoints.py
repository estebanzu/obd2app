"""API endpoint tests: Test Data mode, replay controls and AI prompt payload."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import ai_service
import data_fetcher
from obd_service import service


FAKE_DIAGNOSIS = """## 1. Summary
Most likely an intake vacuum leak. Drive with caution.

## 2. Code Breakdown (Plain English)
P0171 and P0174 indicate a lean condition on both banks.

## 3. Data Analysis
LTFT is +22% at idle and MAF is low at 2.1 g/s.

## 4. Ranked Root Causes
| Rank | Probable Cause | Probability | Supporting Evidence |
| --- | --- | --- | --- |
| 1 | Vacuum leak | 70% | Lean at idle, improves under load |

## 5. Verification Steps
Perform a smoke test.

## 6. Recommended Repair & Estimated Cost
Replace the intake gasket.
"""


class FakeModels:
    def __init__(self):
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(text=FAKE_DIAGNOSIS)


class FakeGeminiClient:
    def __init__(self):
        self.models = FakeModels()


@pytest.fixture
def fake_gemini(monkeypatch):
    client = FakeGeminiClient()
    monkeypatch.setattr(ai_service.AIService, "client", lambda self: client)
    return client


SCENARIO_DTCS = {
    "lean_vacuum_leak": {"P0171", "P0174"},
    "failing_alternator_voltage": {"P0562"},
    "stuck_open_thermostat": {"P0128"},
    "bad_maf_sensor": {"P0101", "P0172"},
    "healthy_baseline": set(),
}

REPLAY_CSV = """TIME,RPM,COOLANT_TEMP,SHORT_FUEL_TRIM_1,LONG_FUEL_TRIM_1,MAF,INTAKE_PRESSURE,THROTTLE_POS,ELM_VOLTAGE
0,750,90,20,22,2.1,34,3.1,14.1
1,800,90,19,21,2.2,35,3.2,14.2
2,850,91,18,20,2.3,36,3.3,14.3
"""


ENRICHMENT = {
    "vehicle": {"year": "2011", "make": "BMW", "model": "528i", "engine": "3.0L N53", "vin": ""},
    "vin": None,
    "recalls": [{
        "campaign": "11V-999",
        "component": "ENGINE AND ENGINE COOLING:INTAKE",
        "summary": "The intake manifold gasket may leak unmetered air into the engine.",
        "consequence": "A lean condition can cause rough idle and a stall.",
        "remedy": "Dealers will replace the intake gasket.",
        "report_date": "2011-05-01",
        "manufacturer": "BMW",
    }],
    "recalls_count": 1,
    "complaints": {
        "total": 42,
        "top_components": [
            {"component": "ENGINE AND ENGINE COOLING", "count": 17},
            {"component": "ELECTRICAL SYSTEM", "count": 9},
        ],
        "samples": [],
    },
    "complaints_count": 42,
    "sources": {},
    "cached": False,
    "errors": [],
}


# ---------------------------------------------------------------------------
# Scenario catalogue / loading
# ---------------------------------------------------------------------------
def test_scenarios_catalogue_lists_all_builtins(client):
    r = client.get("/api/testdata/scenarios")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] >= 5
    ids = {s["id"] for s in data["scenarios"]}
    assert set(SCENARIO_DTCS).issubset(ids)
    lean = next(s for s in data["scenarios"] if s["id"] == "lean_vacuum_leak")
    assert lean["row_count"] >= 10
    assert lean["stored_dtcs"][0]["code"] == "P0171"
    assert lean["interval_ms"] > 0


def test_datasets_endpoint(client, monkeypatch):
    monkeypatch.setattr(data_fetcher, "list_external_datasets", lambda: [{
        "file": "n53_health.csv", "rows": 12, "pids": ["maf", "rpm"], "kind": "telemetry"
    }])
    r = client.get("/api/testdata/datasets")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 1
    assert data["datasets"][0]["file"] == "n53_health.csv"


@pytest.mark.parametrize("scenario_id,expected_codes", SCENARIO_DTCS.items())
def test_load_each_scenario_and_scan(client, scenario_id, expected_codes):
    r = client.post("/api/testdata/load", json={"scenario": scenario_id})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mode"] == "test_data"
    assert data["car_connected"] is True
    assert data["test_data"]["scenario_id"] == scenario_id
    assert data["test_data"]["row_index"] == 0
    assert data["test_data"]["row_count"] >= 10

    scan = client.post("/api/scan").json()
    codes = {d["code"] for d in scan["stored_dtcs"]}
    assert codes == expected_codes
    assert scan["source"] == "test_data"
    assert isinstance(scan["freeze_frame"], dict)
    assert scan["live_pids"]["rpm"]["value"] is not None

    status = client.get("/api/status").json()
    assert status["mode"] == "test_data"
    assert status["test_data"]["scenario_id"] == scenario_id


def test_connect_endpoint_can_enter_test_data_mode(client):
    r = client.post("/api/connect", json={"test_data": True, "scenario": "healthy_baseline"})
    assert r.status_code == 200
    data = r.json()
    assert data["mode"] == "test_data"
    assert data["scan"]["stored_dtcs"] == []
    assert data["scan"]["live_pids"]["rpm"]["value"] == pytest.approx(798)
    assert client.post("/api/disconnect").json()["mode"] == "disconnected"


def test_load_unknown_scenario_returns_400(client):
    r = client.post("/api/testdata/load", json={"scenario": "../../etc/passwd"})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Telemetry / replay controls
# ---------------------------------------------------------------------------
def test_csv_upload_and_playback_controls(client):
    r = client.post("/api/testdata/upload", json={"csv_text": REPLAY_CSV, "csv_filename": "drive.csv"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["test_data"]["kind"] == "csv"
    assert data["test_data"]["row_count"] == 3
    assert data["scan"]["live_pids"]["rpm"]["value"] == pytest.approx(750)

    once = client.get("/api/telemetry?once=true").json()
    assert once["pids"]["rpm"]["value"] == pytest.approx(750)
    assert once["replay"]["row_index"] == 0
    assert once["replay"]["row_count"] == 3

    stepped = client.post("/api/testdata/control", json={"action": "step"}).json()
    assert stepped["replay"]["row_index"] == 1
    assert stepped["live_pids"]["rpm"]["value"] == pytest.approx(800)

    back = client.post("/api/testdata/control", json={"action": "prev"}).json()
    assert back["replay"]["row_index"] == 0

    seek = client.post("/api/testdata/control", json={"action": "seek", "index": 2}).json()
    assert seek["replay"]["row_index"] == 2
    assert seek["live_pids"]["rpm"]["value"] == pytest.approx(850)

    clamped = client.post("/api/testdata/control", json={"action": "seek", "index": 999}).json()
    assert clamped["replay"]["row_index"] == 2

    current = client.get("/api/testdata/current").json()
    assert current["replay"]["row_index"] == 2
    assert current["live_pids"]["maf"]["value"] == pytest.approx(2.3)


def test_play_advances_telemetry_and_pause_stops(client):
    client.post("/api/testdata/load", json={"scenario": "healthy_baseline"})
    play = client.post("/api/testdata/control", json={"action": "play"}).json()
    assert play["replay"]["playing"] is True

    first = client.get("/api/telemetry?once=true").json()
    second = client.get("/api/telemetry?once=true").json()
    assert first["replay"]["row_index"] == 0
    assert second["replay"]["row_index"] == 1
    assert second["pids"]["rpm"]["value"] is not None

    paused = client.post("/api/testdata/control", json={"action": "pause"}).json()
    assert paused["replay"]["playing"] is False
    row = paused["replay"]["row_index"]
    again = client.get("/api/telemetry?once=true").json()
    assert again["replay"]["row_index"] == row


def test_control_requires_test_data_mode(client):
    r = client.post("/api/testdata/control", json={"action": "step"})
    assert r.status_code == 400
    assert "Test Data" in r.json()["detail"]


def test_unknown_control_action_returns_400(client):
    client.post("/api/testdata/load", json={"scenario": "lean_vacuum_leak"})
    r = client.post("/api/testdata/control", json={"action": "explode"})
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# AI diagnose: exact prompt payload + response parsing
# ---------------------------------------------------------------------------
def test_diagnose_prompt_includes_dtcs_freeze_frame_live_pids_and_nhtsa(client, fake_gemini):
    load = client.post("/api/testdata/load", json={"scenario": "lean_vacuum_leak"}).json()
    scan = load["scan"]

    r = client.post("/api/diagnose", json={
        "vehicle": {"year": "2011", "make": "BMW", "model": "528i", "engine": "3.0L N53"},
        "symptoms": "Rough idle and a hiss from the intake.",
        "snapshot": scan,
        "enrichment": ENRICHMENT,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["diagnosis"] == FAKE_DIAGNOSIS
    assert body["session_id"]
    assert body["snapshot"]["stored_dtcs"][0]["code"] == "P0171"
    assert body["enrichment"]["recalls_count"] == 1

    assert len(fake_gemini.models.calls) == 1
    call = fake_gemini.models.calls[0]
    assert call["model"] == ai_service.ai.model
    prompt = call["contents"][0].parts[0].text

    # DTCs, freeze frame, live PIDs and NHTSA context must all be present.
    assert "P0171" in prompt and "P0174" in prompt
    assert "DTC_RPM" in prompt and "DTC_LONG_FUEL_TRIM_1" in prompt
    assert "live_pids" in prompt and '"rpm"' in prompt and '"ltft_b1"' in prompt
    assert "11V-999" in prompt
    assert "ENGINE AND ENGINE COOLING:INTAKE" in prompt
    assert "Owner complaints: 42 total" in prompt
    assert "NHTSA Safety & Defect Context" in prompt
    assert "### OBD-II Telemetry Snapshot (JSON)" in prompt
    assert "Rough idle and a hiss" in prompt
    assert "ASE-certified Master Automobile Technician" in call["config"].system_instruction

    # Stored session can be reopened and used for chat context.
    sessions = client.get("/api/sessions").json()
    assert sessions[0]["id"] == body["session_id"]
    stored = client.get(f"/api/sessions/{body['session_id']}").json()
    assert stored["enrichment"]["complaints_count"] == 42


def test_diagnose_automatic_enrichment_is_injected(client, fake_gemini, monkeypatch):
    calls = []

    def fake_enrich(vehicle, **kwargs):
        calls.append(vehicle)
        return ENRICHMENT

    monkeypatch.setattr(data_fetcher, "enrich_vehicle", fake_enrich)
    client.post("/api/testdata/load", json={"scenario": "lean_vacuum_leak"})
    r = client.post("/api/diagnose", json={
        "vehicle": {"year": "2011", "make": "BMW", "model": "528i"},
        "symptoms": "Lean at idle",
    })
    assert r.status_code == 200
    assert calls and calls[0]["make"] == "BMW"
    prompt = fake_gemini.models.calls[0]["contents"][0].parts[0].text
    assert "11V-999" in prompt


def test_diagnose_can_disable_web_enrichment(client, fake_gemini, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("enrichment should not run")

    monkeypatch.setattr(data_fetcher, "enrich_vehicle", boom)
    client.post("/api/testdata/load", json={"scenario": "healthy_baseline"})
    r = client.post("/api/diagnose", json={
        "vehicle": {"year": "2020", "make": "Honda", "model": "Civic"},
        "use_enrichment": False,
    })
    assert r.status_code == 200
    assert r.json()["enrichment"] is None


def test_diagnose_without_api_key_returns_502(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    ai_service.ai.reset()
    client.post("/api/testdata/load", json={"scenario": "healthy_baseline"})
    r = client.post("/api/diagnose", json={
        "vehicle": {"year": "2020", "make": "Honda", "model": "Civic"},
        "use_enrichment": False,
    })
    assert r.status_code == 502
    assert "GEMINI_API_KEY" in r.json()["detail"]


# ---------------------------------------------------------------------------
# NHTSA endpoint
# ---------------------------------------------------------------------------
def test_vehicle_enrichment_endpoint(client, monkeypatch):
    monkeypatch.setattr(data_fetcher, "enrich_vehicle", lambda vehicle, **kw: ENRICHMENT)
    r = client.get("/api/vehicle/enrichment", params={"year": "2011", "make": "BMW", "model": "528i"})
    assert r.status_code == 200
    assert r.json()["recalls_count"] == 1
    assert r.json()["complaints_count"] == 42


def test_vehicle_enrichment_requires_identifier(client):
    r = client.get("/api/vehicle/enrichment")
    assert r.status_code == 400


def test_clear_codes_in_test_data_mode(client):
    client.post("/api/testdata/load", json={"scenario": "lean_vacuum_leak"})
    cleared = client.post("/api/clear").json()
    assert cleared["ok"] is True
    scan = client.post("/api/scan").json()
    assert scan["stored_dtcs"] == []
