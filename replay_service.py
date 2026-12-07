"""
Test Data / CSV Replay service.

Loads a built-in diagnostic scenario (``test_data/scenarios/*.json``), a
downloaded GitHub CSV log, or an uploaded CSV, and exposes it through the same
shape as a live vehicle so the existing gauges, scan and AI diagnostic
endpoints keep working unchanged.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from data_fetcher import (
    EXTRA_PIDS,
    FREEZE_FRAME_NAMES,
    PID_META,
    SCENARIOS_DIR,
    STANDARD_PIDS,
    list_external_datasets,
    load_external_dataset,
    parse_number,
    parse_obd_csv,
    rows_to_snapshot,
)

log = logging.getLogger("replay_service")


def _clean_dtcs(items: Any) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for item in items or []:
        if isinstance(item, str):
            out.append({"code": item.strip().upper(), "description": "Diagnostic trouble code"})
        elif isinstance(item, dict) and item.get("code"):
            out.append({
                "code": str(item["code"]).strip().upper(),
                "description": str(item.get("description") or "Diagnostic trouble code"),
                **({"module": str(item["module"])} if item.get("module") else {}),
            })
    return out


def _scenario_path(scenario_id: str, scenarios_dir: Optional[Path] = None) -> Path:
    safe = Path(str(scenario_id or "")).name
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", safe or ""):
        raise ValueError("Invalid scenario id")
    if safe.endswith(".json"):
        safe = safe[:-5]
    path = Path(scenarios_dir or SCENARIOS_DIR) / f"{safe}.json"
    if not path.exists():
        raise FileNotFoundError(f"Scenario not found: {safe}")
    return path


def load_scenario(scenario_id: str, scenarios_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate a scenario JSON file."""
    path = _scenario_path(scenario_id, scenarios_dir)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Scenario {path.name} must contain a JSON object")
    data.setdefault("id", path.stem)
    data.setdefault("name", path.stem.replace("_", " ").title())
    data.setdefault("description", "")
    data.setdefault("vehicle", {})
    data.setdefault("symptoms", "")
    data.setdefault("dtcs", {})
    data.setdefault("freeze_frame", {"dtc": None, "data": {}})
    timeline = data.get("timeline") or {}
    data["timeline"] = {
        "interval_ms": int(timeline.get("interval_ms") or 800),
        "rows": timeline.get("rows") or [],
    }
    data["_path"] = str(path)
    return data


def scenario_summary(data: Dict[str, Any]) -> Dict[str, Any]:
    dtcs = data.get("dtcs") or {}
    stored = _clean_dtcs(dtcs.get("stored"))
    pending = _clean_dtcs(dtcs.get("pending"))
    rows = (data.get("timeline") or {}).get("rows") or []
    return {
        "id": data.get("id"),
        "name": data.get("name"),
        "description": data.get("description", ""),
        "vehicle": data.get("vehicle", {}),
        "symptoms": data.get("symptoms", ""),
        "stored_dtcs": stored,
        "pending_dtcs": pending,
        "dtc_count": len(stored) + len(pending),
        "row_count": len(rows),
        "interval_ms": (data.get("timeline") or {}).get("interval_ms", 800),
        "expected_keywords": data.get("expected_keywords", []),
    }


def list_scenarios(scenarios_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    directory = Path(scenarios_dir or SCENARIOS_DIR)
    if not directory.exists():
        return []
    items: List[Dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            items.append(scenario_summary(load_scenario(path.stem, directory)))
        except Exception as exc:
            log.warning("Invalid scenario %s: %s", path, exc)
    return items


class ReplayController:
    """Cursor + playback state for one loaded scenario/CSV log."""

    def __init__(self) -> None:
        self.lock = None  # set by OBDService when attached (RLock)
        self.reset()

    # ------------------------------------------------------------------
    def reset(self) -> None:
        self.kind: Optional[str] = None          # scenario | csv
        self.scenario: Optional[Dict[str, Any]] = None
        self.parsed: Optional[Dict[str, Any]] = None
        self.rows: List[Dict[str, Any]] = []
        self.cursor = 0
        self.playing = False
        self.interval_ms = 800
        self.label = "Test data"
        self.vehicle: Dict[str, Any] = {}
        self.symptoms = ""
        self.stored_dtcs: List[Dict[str, str]] = []
        self.pending_dtcs: List[Dict[str, str]] = []
        self.freeze_frame: Dict[str, Any] = {"dtc": None, "data": {}}
        self.cleared = False
        self.t0 = time.time()

    # ------------------------------------------------------------------
    def _install_scenario(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.reset()
        self.kind = "scenario"
        self.scenario = data
        self.vehicle = dict(data.get("vehicle") or {})
        self.symptoms = str(data.get("symptoms") or "")
        dtcs = data.get("dtcs") or {}
        self.stored_dtcs = _clean_dtcs(dtcs.get("stored"))
        self.pending_dtcs = _clean_dtcs(dtcs.get("pending"))
        self.freeze_frame = data.get("freeze_frame") or {"dtc": None, "data": {}}
        self.interval_ms = int((data.get("timeline") or {}).get("interval_ms") or 800)
        self.label = data.get("name") or data.get("id") or "Scenario"

        rows: List[Dict[str, Any]] = []
        for i, raw in enumerate((data.get("timeline") or {}).get("rows") or []):
            rows.append(self._normalize_row(raw, i))
        if not rows:
            # Allow a static scenario with a single live_pids block.
            rows = [self._normalize_row(data.get("live_pids") or {}, 0)]
        self.rows = rows
        self.parsed = None
        return self.info()

    def _normalize_row(self, raw: Dict[str, Any], index: int) -> Dict[str, Any]:
        row: Dict[str, Any] = {}
        for key in PID_META:
            row[key] = parse_number(raw.get(key))
        t = parse_number(raw.get("t", raw.get("time")))
        row["t"] = t if t is not None else round(index * self.interval_ms / 1000.0, 3)
        note = raw.get("note") or raw.get("event")
        if note:
            row["note"] = str(note)
        extra: Dict[str, Any] = {}
        for key, value in raw.items():
            if key in PID_META or key in ("t", "time", "note", "event"):
                continue
            num = parse_number(value)
            if num is not None:
                extra[key] = num
        if extra:
            row["_extra"] = extra
        return row

    def _install_csv(self, parsed: Dict[str, Any], label: Optional[str] = None) -> Dict[str, Any]:
        self.reset()
        self.kind = "csv"
        self.parsed = parsed
        self.rows = parsed.get("rows") or []
        self.interval_ms = 800
        self.label = label or parsed.get("filename") or "CSV log"
        self.stored_dtcs = [
            {"code": code, "description": "DTC found in CSV log"}
            for code in (parsed.get("dtcs") or [])
        ]
        self.pending_dtcs = []
        self.freeze_frame = {"dtc": None, "data": {}}
        return self.info()

    # ------------------------------------------------------------------
    def load_scenario(self, scenario_id: str, scenarios_dir: Optional[Path] = None) -> Dict[str, Any]:
        return self._install_scenario(load_scenario(scenario_id, scenarios_dir))

    def load_external_dataset(self, filename: str) -> Dict[str, Any]:
        return self._install_csv(load_external_dataset(filename), filename)

    def load_csv_text(self, csv_text: Union[str, bytes], filename: Optional[str] = None) -> Dict[str, Any]:
        parsed = parse_obd_csv(csv_text, filename=filename or "uploaded.csv")
        if parsed.get("error"):
            raise ValueError(parsed["error"])
        if not parsed.get("rows"):
            raise ValueError("CSV contained no readable OBD-II rows")
        return self._install_csv(parsed, filename or "uploaded.csv")

    # ------------------------------------------------------------------
    def _row(self, index: Optional[int] = None) -> Optional[Dict[str, Any]]:
        if not self.rows:
            return None
        idx = self.cursor if index is None else index
        idx = max(0, min(int(idx), len(self.rows) - 1))
        return self.rows[idx]

    def _pids_for(self, row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not row:
            return {}
        out: Dict[str, Any] = {}
        for key in STANDARD_PIDS:
            value = row.get(key)
            if value is None:
                continue
            meta = PID_META[key]
            out[key] = {"label": meta["label"], "value": value, "unit": meta["unit"],
                        "min": meta.get("min"), "max": meta.get("max")}
        return out

    def _extras_for(self, row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not row:
            return {}
        out: Dict[str, Any] = {}
        for key in EXTRA_PIDS:
            value = row.get(key)
            if value is None:
                continue
            meta = PID_META[key]
            out[key] = {"label": meta["label"], "value": value, "unit": meta["unit"]}
        for key, value in (row.get("_extra") or {}).items():
            out[key] = {"label": key.replace("_", " ").title(), "value": value, "unit": ""}
        return out

    def info(self) -> Dict[str, Any]:
        scenario = self.scenario or {}
        return {
            "loaded": bool(self.rows),
            "kind": self.kind,
            "label": self.label,
            "scenario_id": scenario.get("id") if self.kind == "scenario" else None,
            "source": scenario.get("id") if self.kind == "scenario" else self.label,
            "description": scenario.get("description", "") if self.kind == "scenario" else "",
            "vehicle": self.vehicle,
            "symptoms": self.symptoms,
            "row_index": self.cursor,
            "row_count": len(self.rows),
            "playing": self.playing,
            "interval_ms": self.interval_ms,
            "cleared": self.cleared,
            "stored_dtcs": [] if self.cleared else self.stored_dtcs,
            "pending_dtcs": [] if self.cleared else self.pending_dtcs,
            "at_end": bool(self.rows) and self.cursor >= len(self.rows) - 1,
        }

    def replay_block(self, row_index: Optional[int] = None) -> Dict[str, Any]:
        idx = self.cursor if row_index is None else row_index
        row = self._row(idx)
        info = self.info()
        return {
            "label": info["label"],
            "kind": info["kind"],
            "scenario_id": info["scenario_id"],
            "row_index": idx,
            "row_count": len(self.rows),
            "playing": self.playing,
            "interval_ms": self.interval_ms,
            "t": row.get("t") if row else None,
            "note": row.get("note") if row else None,
        }

    # ------------------------------------------------------------------
    def live(self, advance: bool = True) -> Dict[str, Any]:
        """Return the current live PIDs; advance automatically while playing."""
        idx = self.cursor
        row = self._row(idx)
        payload = {
            "vehicle_type": "ice",
            "pids": self._pids_for(row),
            "ts": time.time(),
            "replay": self.replay_block(idx),
            "source": "test_data",
        }
        if row and row.get("note"):
            payload["note"] = row["note"]
        if advance and self.playing:
            self._advance()
        return payload

    def _advance(self) -> None:
        if not self.rows:
            self.playing = False
            return
        if self.cursor < len(self.rows) - 1:
            self.cursor += 1
        else:
            self.playing = False

    def step(self, delta: int = 1) -> int:
        self.playing = False
        if self.rows:
            self.cursor = max(0, min(self.cursor + int(delta), len(self.rows) - 1))
        return self.cursor

    def seek(self, index: int) -> int:
        self.playing = False
        if self.rows:
            self.cursor = max(0, min(int(index), len(self.rows) - 1))
        else:
            self.cursor = 0
        return self.cursor

    def control(self, action: str, index: Optional[int] = None) -> Dict[str, Any]:
        action = (action or "").lower().strip()
        if action in ("play", "resume", "start"):
            if self.rows and self.cursor >= len(self.rows) - 1:
                self.cursor = 0
            self.playing = True
        elif action in ("pause", "stop"):
            self.playing = False
        elif action in ("toggle",):
            self.playing = not self.playing
        elif action in ("step", "next", "forward"):
            self.step(1)
        elif action in ("back", "prev", "previous", "rewind"):
            self.step(-1)
        elif action in ("seek", "scrub", "goto"):
            self.seek(0 if index is None else index)
        elif action in ("reset", "restart"):
            self.seek(0)
        else:
            raise ValueError(f"Unknown playback action: {action}")
        return self.snapshot()

    # ------------------------------------------------------------------
    def snapshot(self, index: Optional[int] = None) -> Dict[str, Any]:
        idx = self.cursor if index is None else max(0, min(int(index), max(len(self.rows) - 1, 0)))
        row = self._row(idx)
        stored = [] if self.cleared else list(self.stored_dtcs)
        pending = [] if self.cleared else list(self.pending_dtcs)
        live = self._pids_for(row)
        extras = self._extras_for(row)
        replay = self.replay_block(idx)

        if self.kind == "scenario" and self.freeze_frame and self.freeze_frame.get("dtc") and not self.cleared:
            freeze = json.loads(json.dumps(self.freeze_frame))  # defensive copy
        else:
            data: Dict[str, Any] = {}
            if row:
                for key, ff_name in FREEZE_FRAME_NAMES.items():
                    if row.get(key) is not None:
                        data[ff_name] = {"value": row[key], "unit": PID_META[key]["unit"]}
            dtc = stored[0] if stored else None
            freeze = {"dtc": dtc, "data": data}

        return {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "source": "test_data" if self.kind == "scenario" else "csv_replay",
            "vehicle_type": "ICE",
            "protocol": "Test Data / CSV replay",
            "scenario": (self.scenario or {}).get("id") if self.kind == "scenario" else None,
            "label": self.label,
            "mil_on": bool(stored),
            "dtc_count": len(stored),
            "stored_dtcs": stored,
            "pending_dtcs": pending,
            "permanent_dtcs": [],
            "freeze_frame": freeze,
            "live_pids": live,
            "extra_pids": extras,
            "replay": replay,
        }

    def clear_dtcs(self) -> Dict[str, Any]:
        self.cleared = True
        return {
            "ok": True,
            "message": f"Test-data DTCs cleared ({self.label}). Reload the scenario to restore them.",
        }
