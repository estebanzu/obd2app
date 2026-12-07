"""
External OBD-II data integrations.

Two jobs:

1. Pull public OBD-II CSV logs and the standard PID table from GitHub into
   ``test_data/external/`` (with a manifest and normalized JSON copies) and
   provide a forgiving parser that maps Car Scanner / Torque Pro / GitHub
   column names onto the app's canonical telemetry keys.

2. Enrich a vehicle with free NHTSA web services (vPIC VIN decoder, recalls,
   complaints), caching every response under ``test_data/cache/nhtsa`` so the
   app and the test suite keep working offline.

Run directly to (re)download the public datasets::

    python data_fetcher.py            # skip files that already exist
    python data_fetcher.py --force    # refresh everything
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

log = logging.getLogger("data_fetcher")

BASE_DIR = Path(__file__).resolve().parent
TEST_DATA_DIR = Path(os.getenv("OBD2_TEST_DATA_DIR", str(BASE_DIR / "test_data")))
EXTERNAL_DIR = TEST_DATA_DIR / "external"
CACHE_DIR = TEST_DATA_DIR / "cache"
SCENARIOS_DIR = TEST_DATA_DIR / "scenarios"
UPLOADS_DIR = TEST_DATA_DIR / "uploads"

USER_AGENT = "obd2-ai-diagnostic/1.1 (+https://github.com/) python-urllib"


# ---------------------------------------------------------------------------
# Public datasets
# ---------------------------------------------------------------------------
EXTERNAL_DATASETS: List[Dict[str, str]] = [
    {
        "filename": "n53_airleak_MAF_NOx.csv",
        "url": "https://raw.githubusercontent.com/edgeimpulse/example-obd-automotive-data-collection/main/n53_airleak_MAF_NOx.csv",
        "kind": "telemetry",
        "description": "BMW N53 intake air-leak log (RPM, pedal, MAF, NOx)",
    },
    {
        "filename": "n53_healthy_MAF_NOx.csv",
        "url": "https://raw.githubusercontent.com/edgeimpulse/example-obd-automotive-data-collection/main/n53_healthy_MAF_NOx.csv",
        "kind": "telemetry",
        "description": "BMW N53 healthy baseline log (RPM, pedal, MAF, NOx)",
    },
    {
        "filename": "obd2_std_PIDs.csv",
        "url": "https://raw.githubusercontent.com/AustinMurphy/OBD2-Scantool/master/obd2_std_PIDs.csv",
        "kind": "reference",
        "description": "OBD-II standard PID definitions (Mode/PID/bytes/formula)",
    },
]


# ---------------------------------------------------------------------------
# Canonical PID metadata
# ---------------------------------------------------------------------------
STANDARD_PIDS: Dict[str, Dict[str, Any]] = {
    "rpm": {"label": "Engine RPM", "unit": "rpm", "min": 0, "max": 7000},
    "coolant_temp": {"label": "Coolant Temp", "unit": "°C", "min": -40, "max": 130},
    "stft_b1": {"label": "Short-Term Fuel Trim B1", "unit": "%", "min": -25, "max": 25},
    "ltft_b1": {"label": "Long-Term Fuel Trim B1", "unit": "%", "min": -25, "max": 25},
    "maf": {"label": "MAF Airflow", "unit": "g/s", "min": 0, "max": 250},
    "map": {"label": "Intake Manifold Pressure", "unit": "kPa", "min": 0, "max": 255},
    "throttle": {"label": "Throttle Position", "unit": "%", "min": 0, "max": 100},
    "voltage": {"label": "Control Module Voltage", "unit": "V", "min": 0, "max": 16},
}

EXTRA_PIDS: Dict[str, Dict[str, Any]] = {
    "speed": {"label": "Vehicle Speed", "unit": "km/h", "min": 0, "max": 255},
    "engine_load": {"label": "Engine Load", "unit": "%", "min": 0, "max": 100},
    "intake_temp": {"label": "Intake Air Temp", "unit": "°C", "min": -40, "max": 130},
    "stft_b2": {"label": "Short-Term Fuel Trim B2", "unit": "%", "min": -25, "max": 25},
    "ltft_b2": {"label": "Long-Term Fuel Trim B2", "unit": "%", "min": -25, "max": 25},
    "timing_advance": {"label": "Timing Advance", "unit": "°", "min": -64, "max": 64},
    "runtime": {"label": "Run Time", "unit": "s", "min": 0, "max": 65535},
    "fuel_level": {"label": "Fuel Level", "unit": "%", "min": 0, "max": 100},
    "o2_b1s1": {"label": "O2 Sensor B1S1", "unit": "V", "min": 0, "max": 1.275},
    "o2_b1s2": {"label": "O2 Sensor B1S2", "unit": "V", "min": 0, "max": 1.275},
    "baro": {"label": "Barometric Pressure", "unit": "kPa", "min": 0, "max": 255},
    "ambient_temp": {"label": "Ambient Air Temp", "unit": "°C", "min": -40, "max": 130},
    "commanded_equiv_ratio": {"label": "Commanded Equivalence Ratio", "unit": "ratio", "min": 0, "max": 2},
    "nox": {"label": "NOx", "unit": "ppm", "min": 0, "max": 2000},
    "pedal": {"label": "Accelerator Pedal", "unit": "%", "min": 0, "max": 100},
}

PID_META: Dict[str, Dict[str, Any]] = {**STANDARD_PIDS, **EXTRA_PIDS}

# python-OBD style freeze-frame names used by the AI prompt / existing UI.
FREEZE_FRAME_NAMES = {
    "rpm": "DTC_RPM",
    "speed": "DTC_SPEED",
    "coolant_temp": "DTC_COOLANT_TEMP",
    "engine_load": "DTC_ENGINE_LOAD",
    "stft_b1": "DTC_SHORT_FUEL_TRIM_1",
    "ltft_b1": "DTC_LONG_FUEL_TRIM_1",
    "stft_b2": "DTC_SHORT_FUEL_TRIM_2",
    "ltft_b2": "DTC_LONG_FUEL_TRIM_2",
    "maf": "DTC_MAF",
    "map": "DTC_INTAKE_PRESSURE",
    "throttle": "DTC_THROTTLE_POS",
    "intake_temp": "DTC_INTAKE_TEMP",
    "voltage": "DTC_CONTROL_MODULE_VOLTAGE",
}

_TIME_NAMES = {
    "time", "time s", "time ms", "time us", "timestamp", "timestamp s",
    "device time", "device time s", "log time", "log time s", "elapsed time",
    "elapsed", "seconds", "sec", "t",
}

_NULL_TOKENS = {"", "-", "--", "n/a", "na", "null", "none", "nan", "n.a.", "not available", "?"}
_DTC_RE = re.compile(r"\b([PBCU][0-9A-F]{4})\b", re.IGNORECASE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Small JSON / file helpers
# ---------------------------------------------------------------------------
def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _slug(value: str, max_len: int = 90) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value)).strip("-")
    return (slug or "item")[:max_len]


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------
def _http_get(url: str, timeout: float = 30.0) -> bytes:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Refusing non-HTTPS URL: {url}")
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/csv, text/plain, */*",
    })
    context = ssl.create_default_context()
    # Scheme validated as https-only above
    with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:  # nosec B310
        return resp.read()


def _http_json(url: str, timeout: float = 15.0) -> Any:
    raw = _http_get(url, timeout=timeout)
    text = raw.decode("utf-8-sig", errors="replace").strip()
    if not text:
        raise RuntimeError(f"Empty response from {url}")
    if text[:1] == "<":
        snippet = re.sub(r"<[^>]+>", " ", text)[:160].strip()
        raise RuntimeError(f"Non-JSON/HTML response from {url}: {snippet}")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from {url}: {exc}") from exc


def _cache_file(cache_dir: Path, kind: str, key: str) -> Path:
    return Path(cache_dir) / kind / f"{_slug(key)}.json"


def _fetch_cached_json(kind: str, key: str, url: str, *, force: bool = False,
                       cache_dir: Optional[Path] = None, ttl: int = 86400,
                       timeout: float = 15.0) -> Dict[str, Any]:
    """Fetch JSON with a durable on-disk cache.

    Returns ``{"data", "cached", "stale", "fetched_at", "error"}``.  A cached
    copy is returned even when the network is unavailable (marked stale).
    """
    cache_dir = Path(cache_dir or CACHE_DIR)
    path = _cache_file(cache_dir, kind, key)
    cached: Optional[Dict[str, Any]] = None
    if path.exists():
        try:
            cached = _read_json(path)
        except Exception:
            cached = None

    fresh = False
    if cached and cached.get("fetched_at"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(cached["fetched_at"])).total_seconds()
            fresh = age < ttl
        except Exception:
            fresh = False

    if cached is not None and not force and fresh:
        return {"data": cached.get("data"), "cached": True, "stale": False,
                "fetched_at": cached.get("fetched_at"), "error": None}

    try:
        data = _http_json(url, timeout=timeout)
        record = {"fetched_at": _now_iso(), "url": url, "data": data}
        _write_json(path, record)
        return {"data": data, "cached": False, "stale": False,
                "fetched_at": record["fetched_at"], "error": None}
    except Exception as exc:
        log.warning("Fetch failed for %s: %s", url, exc)
        if cached is not None:
            return {"data": cached.get("data"), "cached": True, "stale": True,
                    "fetched_at": cached.get("fetched_at"), "error": str(exc)}
        return {"data": None, "cached": False, "stale": False,
                "fetched_at": None, "error": str(exc)}


# ---------------------------------------------------------------------------
# CSV parsing / normalization
# ---------------------------------------------------------------------------
def normalize_header(header: str) -> Tuple[Optional[str], str]:
    """Map a CSV column header to ``(canonical_pid, unit)``.

    Handles ``RPM``, ``RPM [RPM]``, ``Engine RPM(rpm)``, ``SHORT_FUEL_TRIM_1``,
    ``Short Term Fuel Trim Bank 1 (%)`` and the usual Torque Pro / Car Scanner
    spellings.  Returns ``(None, unit)`` for unrecognised columns.
    """
    original = str(header or "").strip()
    if not original:
        return None, ""
    unit_match = re.search(r"[\[(]([^\])]*)[\])]", original)
    unit = (unit_match.group(1).strip() if unit_match else "")

    base = re.sub(r"[\[(].*?[\])]", " ", original)
    base = base.replace("°", " ").replace("%", " percent ").replace("µ", "u")
    base = re.sub(r"[^A-Za-z0-9]+", " ", base).strip().lower()
    base = re.sub(r"\s+", " ", base)
    tokens = base.split()

    if not base:
        return None, unit
    if base in _TIME_NAMES or (base.startswith("time") and len(tokens) <= 3):
        return "__time__", unit
    if "dtc" in tokens or "trouble" in tokens and "code" in tokens or base in ("fault code", "fault codes"):
        return "__dtc__", unit

    if "rpm" in tokens or "engine speed" in base or "engine rpm" in base:
        return "rpm", unit or "rpm"

    if "coolant" in base and ("temp" in base or "temperature" in base):
        return "coolant_temp", unit or "°C"

    if "trim" in base and ("fuel" in base or "stft" in base or "ltft" in base or "short" in base or "long" in base):
        bank2 = "bank 2" in base or "b2" in tokens or (tokens and tokens[-1] in ("2", "b2"))
        if "short" in base or "stft" in base:
            return ("stft_b2" if bank2 else "stft_b1"), unit or "%"
        if "long" in base or "ltft" in base:
            return ("ltft_b2" if bank2 else "ltft_b1"), unit or "%"

    if "maf" in tokens or "mass air" in base or "air flow" in base and "mass" in base:
        return "maf", unit or "g/s"

    if base in ("map", "manifold absolute pressure") or "manifold" in base and "pressure" in base \
            or "intake" in base and "pressure" in base or "boost" in base:
        return "map", unit or "kPa"

    if "pedal" in base or "accelerator" in base:
        return "throttle", unit or "%"   # OBD-II THROTTLE_POS represents the pedal
    if "throttle" in base or "tps" in tokens:
        return "throttle", unit or "%"

    if "volt" in base or base in ("battery", "batt", "elm"):
        return "voltage", unit or "V"

    if "nox" in tokens or base.startswith("nox") or "nitrogen" in base:
        return "nox", unit or "ppm"

    if "vehicle" in base and "speed" in base or base in ("speed", "vehicle speed", "kph", "mph"):
        return "speed", unit or "km/h"
    if "engine" in base and "load" in base or base in ("load", "calc load", "calculated load"):
        return "engine_load", unit or "%"
    if ("intake" in base and ("temp" in base or "temperature" in base)) or base in ("iat", "air temp", "ambient air temp"):
        return "intake_temp", unit or "°C"
    if "timing" in base or "spark advance" in base or "advance" in base:
        return "timing_advance", unit or "°"
    if ("run" in base and "time" in base) or base in ("runtime", "engine runtime"):
        return "runtime", unit or "s"
    if "fuel" in base and ("level" in base or "tank" in base):
        return "fuel_level", unit or "%"
    if "o2" in tokens and ("b1s1" in base or "bank 1 sensor 1" in base or base == "o2 b1s1"):
        return "o2_b1s1", unit or "V"
    if "o2" in tokens and ("b1s2" in base or "bank 1 sensor 2" in base or base == "o2 b1s2"):
        return "o2_b1s2", unit or "V"
    if "baro" in base or "barometric" in base:
        return "baro", unit or "kPa"
    if "ambient" in base or "ambiant" in base:
        return "ambient_temp", unit or "°C"
    if "equiv" in base or "lambda" in base:
        return "commanded_equiv_ratio", unit or "ratio"
    if "pedal" in base:
        return "pedal", unit or "%"
    return None, unit


def parse_number(value: Any) -> Optional[float]:
    """Parse a CSV cell into a float, tolerating units, commas and NaN markers."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            v = float(value)
        except Exception:
            return None
        return v if math.isfinite(v) else None
    text = str(value).strip().replace("\u2212", "-").replace("\u00a0", " ")
    if text.lower() in _NULL_TOKENS:
        return None
    text = text.replace("%", "").replace("°C", "").replace("°F", "").strip()
    # "1,234.5" -> 1234.5 ; European "14,2" -> 14.2
    if "," in text and "." in text:
        text = text.replace(",", "")
    elif "," in text and text.count(",") == 1 and re.fullmatch(r"[-+]?\d+,\d+", text):
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    match = re.search(r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?", text)
    if not match:
        return None
    try:
        v = float(match.group(0))
        return v if math.isfinite(v) else None
    except Exception:
        return None


def parse_time_value(value: Any, unit: str = "") -> Optional[float]:
    """Parse a log timestamp (seconds, milliseconds or ``HH:MM:SS.sss``)."""
    text = str(value or "").strip()
    if not text:
        return None
    clock = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{1,2}(?:\.\d+)?)", text)
    if clock:
        hours = int(clock.group(1) or 0)
        minutes = int(clock.group(2))
        seconds = float(clock.group(3))
        value_s = hours * 3600 + minutes * 60 + seconds
    else:
        value_s = parse_number(text)
    if value_s is None:
        return None
    unit_l = (unit or "").lower()
    if "ms" in unit_l:
        value_s /= 1000.0
    elif "us" in unit_l or "µs" in unit_l:
        value_s /= 1_000_000.0
    return value_s


def _read_text(source: Union[str, bytes, Path, io.IOBase], *, allow_path: bool = True) -> Tuple[str, str]:
    if isinstance(source, Path):
        return source.read_text(encoding="utf-8-sig", errors="replace"), source.name
    if isinstance(source, bytes):
        return source.decode("utf-8-sig", errors="replace"), "<bytes>"
    if hasattr(source, "read"):
        data = source.read()
        return _read_text(data, allow_path=allow_path)
    text = str(source)
    if allow_path and "\n" not in text and "\r" not in text and len(text) < 500 and Path(text).exists():
        p = Path(text)
        return p.read_text(encoding="utf-8-sig", errors="replace"), p.name
    return text, "<string>"


def parse_obd_csv(source: Union[str, bytes, Path, io.IOBase],
                  filename: Optional[str] = None,
                  *, allow_path: bool = True) -> Dict[str, Any]:
    """Normalize an OBD-II CSV log into canonical snapshot rows.

    ``source`` may be CSV text, raw bytes, a filesystem path, or a file-like
    object.  The return value contains ``rows`` (canonical PID -> float|None),
    ``columns`` (original header -> canonical key), ``missing_pids`` and any
    DTCs found in a ``DTC`` column.
    """
    text, auto_name = _read_text(source, allow_path=allow_path)
    name = filename or auto_name
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return {"filename": name, "columns": {}, "pid_columns": {}, "units": {},
                "rows": [], "row_count": 0, "missing_pids": list(STANDARD_PIDS),
                "dtcs": [], "skipped_rows": 0, "error": "empty CSV"}

    lines = text.split("\n")
    # Car Scanner sometimes prefixes "sep=," so Excel opens the file correctly.
    if lines and lines[0].lower().startswith("sep="):
        lines = lines[1:]
    text = "\n".join(lines)

    sample = "\n".join(lines[:8])
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except Exception:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    try:
        raw_headers = next(reader)
    except StopIteration:
        return {"filename": name, "columns": {}, "pid_columns": {}, "units": {},
                "rows": [], "row_count": 0, "missing_pids": list(STANDARD_PIDS),
                "dtcs": [], "skipped_rows": 0, "error": "no header row"}

    headers = [h.strip() for h in raw_headers]
    columns: Dict[str, Optional[str]] = {}
    pid_columns: Dict[str, str] = {}
    units: Dict[str, str] = {}
    for h in headers:
        key, unit = normalize_header(h)
        columns[h] = key
        if key and key not in pid_columns:
            pid_columns[key] = h
            units[key] = unit

    rows: List[Dict[str, Optional[float]]] = []
    dtcs: List[str] = []
    skipped = 0
    time_unit = (units.get("__time__") or "").lower()
    for raw in reader:
        if not raw or all(not str(c).strip() for c in raw):
            continue
        values: Dict[str, Optional[float]] = {}
        raw_dtc_text: List[str] = []
        for idx, header in enumerate(headers):
            cell = raw[idx] if idx < len(raw) else ""
            key = columns.get(header)
            if not key:
                continue
            if key == "__dtc__":
                raw_dtc_text.append(str(cell))
                for m in _DTC_RE.finditer(str(cell)):
                    if m.group(1).upper() not in dtcs:
                        dtcs.append(m.group(1).upper())
                continue
            if key == "__time__":
                v = parse_time_value(cell, time_unit)
                values["t"] = v
                continue
            if key in values:  # duplicate column name: keep the first
                continue
            values[key] = parse_number(cell)
        if not any(v is not None for k, v in values.items() if k != "t"):
            skipped += 1
            continue
        if "t" not in values:
            values["t"] = float(len(rows))
        # Fill every canonical key so consumers see a stable schema.
        for key in PID_META:
            values.setdefault(key, None)
        rows.append(values)

    missing = [k for k in STANDARD_PIDS if k not in pid_columns]
    return {
        "filename": name,
        "columns": columns,
        "pid_columns": pid_columns,
        "units": units,
        "rows": rows,
        "row_count": len(rows),
        "missing_pids": missing,
        "dtcs": dtcs,
        "skipped_rows": skipped,
        "format": "obd2-csv",
    }


def _pid_value(key: str, value: Optional[float], include_meta: bool = True) -> Dict[str, Any]:
    meta = PID_META.get(key, {"label": key, "unit": "", "min": None, "max": None})
    out: Dict[str, Any] = {"label": meta["label"], "value": value, "unit": meta["unit"]}
    if include_meta:
        out["min"] = meta.get("min")
        out["max"] = meta.get("max")
    return out


def row_to_pids(row: Dict[str, Optional[float]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Split a canonical CSV row into live ``pids`` and ``extra_pids`` dicts."""
    live = {k: _pid_value(k, row.get(k), include_meta=True) for k in STANDARD_PIDS if row.get(k) is not None}
    extra = {k: _pid_value(k, row.get(k), include_meta=False) for k in EXTRA_PIDS if row.get(k) is not None}
    return live, extra


def freeze_frame_from_row(row: Dict[str, Optional[float]], dtc: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    data: Dict[str, Any] = {}
    for key, ff_name in FREEZE_FRAME_NAMES.items():
        value = row.get(key)
        if value is not None:
            data[ff_name] = {"value": value, "unit": PID_META[key]["unit"]}
    return {"dtc": dtc, "data": data}


def rows_to_snapshot(parsed: Dict[str, Any], index: int = -1, *,
                     source: str = "csv", vehicle_type: str = "ICE",
                     dtcs: Optional[List[Dict[str, str]]] = None,
                     pending: Optional[List[Dict[str, str]]] = None,
                     label: Optional[str] = None) -> Dict[str, Any]:
    """Build an app-sized scan snapshot from one parsed CSV row."""
    rows = parsed.get("rows") or []
    if not rows:
        return {"timestamp": _now_iso(), "source": source, "vehicle_type": vehicle_type,
                "stored_dtcs": dtcs or [], "pending_dtcs": pending or [],
                "freeze_frame": {"dtc": None, "data": {}}, "live_pids": {},
                "extra_pids": {}, "replay": {"row_index": 0, "row_count": 0}}
    if index < 0:
        index = max(0, len(rows) + index)
    index = max(0, min(index, len(rows) - 1))
    row = rows[index]
    live, extra = row_to_pids(row)
    found = dtcs if dtcs is not None else [
        {"code": c, "description": "DTC found in uploaded CSV log"} for c in (parsed.get("dtcs") or [])
    ]
    first_dtc = found[0] if found else None
    return {
        "timestamp": _now_iso(),
        "source": source,
        "vehicle_type": vehicle_type,
        "protocol": "CSV replay",
        "mil_on": bool(found),
        "dtc_count": len(found),
        "stored_dtcs": found,
        "pending_dtcs": pending or [],
        "permanent_dtcs": [],
        "freeze_frame": freeze_frame_from_row(row, first_dtc),
        "live_pids": live,
        "extra_pids": extra,
        "replay": {
            "row_index": index,
            "row_count": len(rows),
            "t": row.get("t"),
            "label": label or parsed.get("filename") or "CSV",
        },
    }


# ---------------------------------------------------------------------------
# Dataset download / normalization
# ---------------------------------------------------------------------------
def _download(url: str, dest: Path, timeout: float = 60.0, force: bool = False) -> Dict[str, Any]:
    if dest.exists() and dest.stat().st_size > 0 and not force:
        return {"filename": dest.name, "status": "skipped", "bytes": dest.stat().st_size,
                "sha256": _sha256(dest)}
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        raw = _http_get(url, timeout=timeout)
        if not raw:
            raise RuntimeError("empty download")
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        return {"filename": dest.name, "status": "downloaded", "bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest()}
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return {"filename": dest.name, "status": "error", "error": str(exc)}


def _sha256(path: Path) -> str:
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def fetch_external_datasets(force: bool = False, *, normalize: bool = True,
                            timeout: float = 60.0) -> Dict[str, Any]:
    """Download the public CSV datasets into ``test_data/external/``.

    Telemetry logs are additionally parsed and written as
    ``<name>.normalized.json`` so replay mode and tests do not need to parse
    the raw CSV every time.
    """
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)
    results: List[Dict[str, Any]] = []
    for spec in EXTERNAL_DATASETS:
        dest = EXTERNAL_DIR / spec["filename"]
        result = _download(spec["url"], dest, timeout=timeout, force=force)
        result.update({"kind": spec.get("kind", "telemetry"), "url": spec["url"],
                       "description": spec.get("description", "")})
        if result["status"] == "error":
            results.append(result)
            continue
        if normalize and spec.get("kind") == "telemetry":
            try:
                parsed = parse_obd_csv(dest)
                norm_path = dest.with_suffix(".normalized.json")
                _write_json(norm_path, parsed)
                result["normalized"] = str(norm_path.relative_to(BASE_DIR))
                result["rows"] = parsed["row_count"]
                result["pids"] = sorted(parsed["pid_columns"])
            except Exception as exc:
                result["normalize_error"] = str(exc)
        results.append(result)

    manifest = {
        "fetched_at": _now_iso(),
        "directory": str(EXTERNAL_DIR.relative_to(BASE_DIR)),
        "files": results,
    }
    _write_json(EXTERNAL_DIR / "manifest.json", manifest)
    return manifest


def list_external_datasets() -> List[Dict[str, Any]]:
    """Describe replayable CSV files currently in ``test_data/external/``."""
    out: List[Dict[str, Any]] = []
    if not EXTERNAL_DIR.exists():
        return out
    for path in sorted(EXTERNAL_DIR.glob("*.csv")):
        entry: Dict[str, Any] = {
            "file": path.name,
            "path": str(path.relative_to(BASE_DIR)) if path.is_relative_to(BASE_DIR) else str(path),
            "size": path.stat().st_size,
            "kind": "telemetry",
            "rows": None,
            "pids": [],
        }
        try:
            parsed = parse_obd_csv(path)
            entry["rows"] = parsed["row_count"]
            entry["pids"] = sorted(parsed["pid_columns"])
            if not set(parsed["pid_columns"]) & set(STANDARD_PIDS):
                entry["kind"] = "reference"
        except Exception as exc:
            entry["error"] = str(exc)
        out.append(entry)
    return out


def load_external_dataset(filename: str) -> Dict[str, Any]:
    """Load and parse a dataset by filename (path traversal safe)."""
    safe = Path(filename).name
    path = EXTERNAL_DIR / safe
    if not path.exists():
        raise FileNotFoundError(f"Dataset not found: {safe}")
    parsed = parse_obd_csv(path)
    parsed["filename"] = safe
    return parsed


# ---------------------------------------------------------------------------
# NHTSA vPIC / recalls / complaints
# ---------------------------------------------------------------------------
NHTSA_VIN_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/decodevin/{vin}?format=json"
NHTSA_RECALLS_URL = ("https://api.nhtsa.gov/recalls/recallsByVehicle"
                     "?make={make}&model={model}&modelYear={year}")
NHTSA_COMPLAINTS_URL = ("https://api.nhtsa.gov/complaints/complaintsByVehicle"
                        "?make={make}&model={model}&modelYear={year}")

_VPIC_FIELDS = {
    "Model Year": "year",
    "Make": "make",
    "Model": "model",
    "Trim": "trim",
    "Series": "series",
    "Body Class": "body_class",
    "Vehicle Type": "vehicle_type",
    "Plant Country": "plant_country",
    "Manufacturer Name": "manufacturer",
    "Engine Model": "engine_model",
    "Engine Cylinders": "engine_cylinders",
    "Displacement (L)": "displacement_l",
    "Fuel Type - Primary": "fuel_type",
    "Drive Type": "drive_type",
    "Transmission Style": "transmission",
}


def decode_vin(vin: str, *, force: bool = False, cache_dir: Optional[Path] = None,
               timeout: float = 15.0) -> Dict[str, Any]:
    """Decode a VIN with the NHTSA vPIC API (cached)."""
    vin = (vin or "").strip().upper()
    if not vin:
        return {"vin": "", "valid": False, "error": "No VIN supplied",
                "cached": False, "year": "", "make": "", "model": ""}
    url = NHTSA_VIN_URL.format(vin=urllib.parse.quote(vin, safe=""))
    result = _fetch_cached_json("vin", vin, url, force=force, cache_dir=cache_dir,
                                ttl=30 * 86400, timeout=timeout)
    payload = result.get("data")
    decoded: Dict[str, Any] = {
        "vin": vin,
        "valid": False,
        "cached": bool(result.get("cached")),
        "stale": bool(result.get("stale")),
        "fetched_at": result.get("fetched_at"),
        "error": result.get("error") or "",
        "year": "", "make": "", "model": "", "trim": "", "series": "",
        "engine": "", "engine_model": "", "displacement_l": None,
        "body_class": "", "vehicle_type": "", "plant_country": "",
        "manufacturer": "", "fuel_type": "", "drive_type": "",
        "transmission": "", "error_code": None, "error_text": "",
        "variables": {},
    }
    if not isinstance(payload, dict):
        return decoded

    variables: Dict[str, Any] = {}
    for item in payload.get("Results") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Variable") or "").strip()
        value = item.get("Value")
        if not name:
            continue
        if value not in (None, ""):
            variables[name] = value
        if name == "Error Code":
            decoded["error_code"] = value
        elif name == "Error Text":
            decoded["error_text"] = value

    decoded["variables"] = variables
    for src, dst in _VPIC_FIELDS.items():
        if src in variables:
            decoded[dst] = str(variables[src]).strip()
    displacement = parse_number(variables.get("Displacement (L)"))
    if displacement is not None:
        decoded["displacement_l"] = displacement
    cyl = variables.get("Engine Cylinders")
    if cyl not in (None, ""):
        decoded["engine"] = f"{variables.get('Displacement (L)', '')}L {cyl}-cyl".strip()
    elif decoded.get("displacement_l"):
        decoded["engine"] = f"{decoded['displacement_l']}L"
    decoded["valid"] = (decoded["error_code"] in (None, "", "0", 0)) or bool(decoded["make"] or decoded["model"])
    return decoded


def _normalize_recall(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "campaign": str(item.get("NHTSACampaignNumber") or item.get("campaignNumber") or "").strip(),
        "component": str(item.get("Component") or item.get("component") or "").strip(),
        "summary": str(item.get("Summary") or item.get("summary") or "").strip(),
        "consequence": str(item.get("Consequence") or item.get("consequence") or "").strip(),
        "remedy": str(item.get("Remedy") or item.get("remedy") or "").strip(),
        "report_date": str(item.get("ReportReceivedDate") or item.get("reportDate") or "").strip(),
        "manufacturer": str(item.get("Manufacturer") or item.get("manufacturer") or "").strip(),
    }


def get_recalls_result(make: str, model: str, year: Union[str, int], *,
                       force: bool = False, cache_dir: Optional[Path] = None,
                       timeout: float = 15.0) -> Dict[str, Any]:
    make, model, year = str(make or "").strip(), str(model or "").strip(), str(year or "").strip()
    if not (make and model and year):
        return {"items": [], "count": 0, "cached": False, "error": "make, model and year are required",
                "source_url": ""}
    url = NHTSA_RECALLS_URL.format(make=urllib.parse.quote_plus(make),
                                   model=urllib.parse.quote_plus(model),
                                   year=urllib.parse.quote_plus(year))
    result = _fetch_cached_json("recalls", f"{year}-{make}-{model}", url, force=force,
                                cache_dir=cache_dir, ttl=86400, timeout=timeout)
    payload = result.get("data") or {}
    raw = payload.get("results") or payload.get("Results") or [] if isinstance(payload, dict) else []
    items = [_normalize_recall(x) for x in raw if isinstance(x, dict)]
    return {"items": items, "count": len(items), "cached": bool(result.get("cached")),
            "stale": bool(result.get("stale")), "fetched_at": result.get("fetched_at"),
            "error": result.get("error") or "", "source_url": url}


def get_recalls(make: str, model: str, year: Union[str, int], **kwargs: Any) -> List[Dict[str, Any]]:
    """Return normalized recall campaigns (list form convenience wrapper)."""
    return get_recalls_result(make, model, year, **kwargs)["items"]


def _normalize_complaint(item: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "odi_number": str(item.get("odiNumber") or item.get("ODINumber") or "").strip(),
        "component": str(item.get("components") or item.get("Components") or
                         item.get("component") or "Unknown").strip(),
        "summary": str(item.get("summary") or item.get("Summary") or "").strip(),
        "date": str(item.get("dateComplaintFiled") or item.get("DateComplaintFiled") or "").strip(),
        "crash": bool(item.get("crash") or item.get("Crash")),
        "fire": bool(item.get("fire") or item.get("Fire")),
        "injuries": int(parse_number(item.get("injuries") or item.get("Injuries")) or 0),
        "deaths": int(parse_number(item.get("deaths") or item.get("Deaths")) or 0),
    }


def get_complaints_result(make: str, model: str, year: Union[str, int], *,
                          force: bool = False, cache_dir: Optional[Path] = None,
                          timeout: float = 15.0) -> Dict[str, Any]:
    make, model, year = str(make or "").strip(), str(model or "").strip(), str(year or "").strip()
    if not (make and model and year):
        return {"total": 0, "top_components": [], "samples": [], "cached": False,
                "error": "make, model and year are required", "source_url": ""}
    url = NHTSA_COMPLAINTS_URL.format(make=urllib.parse.quote_plus(make),
                                      model=urllib.parse.quote_plus(model),
                                      year=urllib.parse.quote_plus(year))
    result = _fetch_cached_json("complaints", f"{year}-{make}-{model}", url, force=force,
                                cache_dir=cache_dir, ttl=86400, timeout=timeout)
    payload = result.get("data") or {}
    raw = payload.get("results") or payload.get("Results") or [] if isinstance(payload, dict) else []
    items = [_normalize_complaint(x) for x in raw if isinstance(x, dict)]
    counts: Dict[str, int] = {}
    for item in items:
        component = item["component"] or "Unknown"
        counts[component] = counts.get(component, 0) + 1
    top = [{"component": k, "count": v} for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:6]]
    samples = sorted(items, key=lambda x: x.get("date") or "", reverse=True)[:8]
    total = payload.get("count", payload.get("Count", len(items))) if isinstance(payload, dict) else len(items)
    try:
        total = int(total)
    except Exception:
        total = len(items)
    return {"total": total, "top_components": top, "samples": samples, "cached": bool(result.get("cached")),
            "stale": bool(result.get("stale")), "fetched_at": result.get("fetched_at"),
            "error": result.get("error") or "", "source_url": url}


def get_complaints(make: str, model: str, year: Union[str, int], **kwargs: Any) -> Dict[str, Any]:
    """Return grouped complaint data (top components + recent samples)."""
    return get_complaints_result(make, model, year, **kwargs)


def enrich_vehicle(vehicle: Dict[str, Any], *, force: bool = False,
                   cache_dir: Optional[Path] = None, timeout: float = 15.0) -> Dict[str, Any]:
    """Combine VIN decode + recalls + complaints for the AI diagnostic prompt."""
    vehicle = dict(vehicle or {})
    year = str(vehicle.get("year") or "").strip()
    make = str(vehicle.get("make") or "").strip()
    model = str(vehicle.get("model") or "").strip()
    vin = str(vehicle.get("vin") or "").strip().upper()

    errors: List[str] = []
    decoded: Optional[Dict[str, Any]] = None
    if vin:
        decoded = decode_vin(vin, force=force, cache_dir=cache_dir, timeout=timeout)
        if decoded.get("error"):
            errors.append(f"VIN: {decoded['error']}")
        year = year or str(decoded.get("year") or "")
        make = make or str(decoded.get("make") or "")
        model = model or str(decoded.get("model") or "")
        if not year and not make and not model:
            errors.append("VIN could not be decoded into year/make/model")

    recalls = get_recalls_result(make, model, year, force=force, cache_dir=cache_dir, timeout=timeout)
    complaints = get_complaints_result(make, model, year, force=force, cache_dir=cache_dir, timeout=timeout)
    if recalls.get("error") and recalls.get("count", 0) == 0:
        errors.append(f"Recalls: {recalls['error']}")
    if complaints.get("error") and complaints.get("total", 0) == 0:
        errors.append(f"Complaints: {complaints['error']}")

    effective = {**vehicle, "year": year, "make": make, "model": model, "vin": vin}
    return {
        "vehicle": effective,
        "vin": decoded,
        "recalls": recalls.get("items", []),
        "recalls_count": recalls.get("count", 0),
        "complaints": {
            "total": complaints.get("total", 0),
            "top_components": complaints.get("top_components", []),
            "samples": complaints.get("samples", []),
        },
        "complaints_count": complaints.get("total", 0),
        "sources": {
            "vin": NHTSA_VIN_URL.format(vin=vin) if vin else "",
            "recalls": recalls.get("source_url", ""),
            "complaints": complaints.get("source_url", ""),
        },
        "cached": bool((decoded or {}).get("cached") or recalls.get("cached") or complaints.get("cached")),
        "errors": errors,
        "fetched_at": _now_iso(),
    }


def format_enrichment_for_prompt(enrichment: Optional[Dict[str, Any]],
                                 max_recalls: int = 8,
                                 max_complaints: int = 6) -> str:
    """Render NHTSA data as a compact Markdown block for Gemini."""
    if not enrichment:
        return ""
    recalls = enrichment.get("recalls") or []
    complaints = enrichment.get("complaints") or {}
    top = complaints.get("top_components") or []
    vin = enrichment.get("vin") or {}
    vehicle = enrichment.get("vehicle") or {}
    has_data = bool(recalls or complaints.get("total") or vin.get("make") or vin.get("model")
                    or vin.get("valid") or top)
    if not has_data:
        return ""
    lines: List[str] = ["### NHTSA Safety & Defect Context (live web data)"]
    vline = " ".join(str(vehicle.get(k, "")).strip() for k in ("year", "make", "model", "engine")).strip()
    if vline:
        lines.append(f"Vehicle: {vline}")
    if vin.get("valid") or vin.get("make"):
        lines.append(
            f"VIN decode: {vin.get('year', '')} {vin.get('make', '')} {vin.get('model', '')} "
            f"{vin.get('trim', '')} · engine {vin.get('engine') or vin.get('engine_model') or 'n/a'} · "
            f"body {vin.get('body_class') or 'n/a'}"
        )
    if recalls:
        lines.append(f"Recall campaigns ({len(recalls)}):")
        for rec in recalls[:max_recalls]:
            comp = rec.get("component") or "Unknown component"
            summary = (rec.get("summary") or "").replace("\n", " ").strip()
            remedy = (rec.get("remedy") or "").replace("\n", " ").strip()
            lines.append(f"- [{rec.get('campaign') or 'campaign'}] {comp}: {summary[:300]}"
                         + (f" Remedy: {remedy[:180]}" if remedy else ""))
    if complaints.get("total"):
        lines.append(f"Owner complaints: {complaints.get('total')} total. Top recurring components:")
        for item in top[:max_complaints]:
            lines.append(f"- {item.get('component')}: {item.get('count')} complaint(s)")
    if recalls or complaints.get("total"):
        lines.append("Cross-reference any matching DTCs against these campaigns, owner complaints and "
                     "related TSBs. If a factory defect plausibly explains the fault, say so and cite the "
                     "campaign/component. Do not treat the absence of a recall as proof that a system is healthy.")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_report(manifest: Dict[str, Any]) -> None:
    print(f"External datasets -> {EXTERNAL_DIR}")
    for item in manifest.get("files", []):
        status = item.get("status")
        extra = ""
        if item.get("rows") is not None:
            extra = f" · {item['rows']} rows · {', '.join(item.get('pids', []))}"
        if item.get("error"):
            extra += f" · ERROR: {item['error']}"
        print(f"  [{status:>10}] {item['filename']} ({item.get('bytes', 0)} bytes){extra}")
    print(f"Manifest: {EXTERNAL_DIR / 'manifest.json'}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Download and normalize public OBD-II CSV datasets")
    parser.add_argument("--force", action="store_true", help="re-download files that already exist")
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json", action="store_true", help="print the manifest as JSON")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    manifest = fetch_external_datasets(force=args.force, timeout=args.timeout)
    if args.json:
        print(json.dumps(manifest, indent=2))
    else:
        _print_report(manifest)
    return 1 if any(f.get("status") == "error" for f in manifest.get("files", [])) else 0


if __name__ == "__main__":
    sys.exit(main())
