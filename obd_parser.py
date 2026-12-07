"""
Small, dependency-free helpers for decoding ELM327 / OBD-II responses.

The hardware service normally relies on python-OBD, but these pure helpers are
used by the CSV replay layer and by the unit tests.  They cover the common
Mode 01 PIDs, status/error strings returned by cheap ELM327 clones, and Mode 03
DTC payloads.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional

# pid hex -> (key, label, unit, byte count, decoder)
PID_DEFS: Dict[str, Dict[str, Any]] = {
    "0104": {"key": "engine_load", "label": "Calculated Engine Load", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round(a * 100.0 / 255.0, 2)},
    "0105": {"key": "coolant_temp", "label": "Engine Coolant Temp", "unit": "°C", "bytes": 1,
             "decode": lambda a, b: a - 40},
    "0106": {"key": "stft_b1", "label": "Short-Term Fuel Trim B1", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round((a - 128) * 100.0 / 128.0, 2)},
    "0107": {"key": "ltft_b1", "label": "Long-Term Fuel Trim B1", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round((a - 128) * 100.0 / 128.0, 2)},
    "0108": {"key": "stft_b2", "label": "Short-Term Fuel Trim B2", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round((a - 128) * 100.0 / 128.0, 2)},
    "0109": {"key": "ltft_b2", "label": "Long-Term Fuel Trim B2", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round((a - 128) * 100.0 / 128.0, 2)},
    "010B": {"key": "map", "label": "Intake Manifold Pressure", "unit": "kPa", "bytes": 1,
             "decode": lambda a, b: a},
    "010C": {"key": "rpm", "label": "Engine RPM", "unit": "rpm", "bytes": 2,
             "decode": lambda a, b: round((a * 256 + b) / 4.0, 2)},
    "010D": {"key": "speed", "label": "Vehicle Speed", "unit": "km/h", "bytes": 1,
             "decode": lambda a, b: a},
    "010F": {"key": "intake_temp", "label": "Intake Air Temp", "unit": "°C", "bytes": 1,
             "decode": lambda a, b: a - 40},
    "0110": {"key": "maf", "label": "MAF Airflow", "unit": "g/s", "bytes": 2,
             "decode": lambda a, b: round((a * 256 + b) / 100.0, 2)},
    "0111": {"key": "throttle", "label": "Throttle Position", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round(a * 100.0 / 255.0, 2)},
    "011F": {"key": "runtime", "label": "Run Time Since Engine Start", "unit": "s", "bytes": 2,
             "decode": lambda a, b: a * 256 + b},
    "012F": {"key": "fuel_level", "label": "Fuel Tank Level", "unit": "%", "bytes": 1,
             "decode": lambda a, b: round(a * 100.0 / 255.0, 2)},
    "0142": {"key": "voltage", "label": "Control Module Voltage", "unit": "V", "bytes": 2,
             "decode": lambda a, b: round((a * 256 + b) / 1000.0, 3)},
}

_ELM_ERRORS = {
    "NO DATA": "no_data",
    "NODATA": "no_data",
    "?": "unsupported_command",
    "UNABLE TO CONNECT": "unable_to_connect",
    "BUS INIT: ERROR": "bus_init_error",
    "BUS ERROR": "bus_error",
    "CAN ERROR": "can_error",
    "STOPPED": "stopped",
    "ERROR": "error",
    "TIMEOUT": "timeout",
    "SEARCHING...": "searching",
}

_HEX_RE = re.compile(r"(?:^|\s)([0-9A-F]{2})(?=\s|$)")
_DTC_RE = re.compile(r"\b([PBCU][0-9A-F]{4})\b", re.IGNORECASE)


def _hex_bytes(text: str) -> List[int]:
    """Extract a flat list of hex bytes from an ELM327 response.

    Handles both bare payloads ("41 0C 1A F8") and ISO-TP CAN frames
    ("7E8 04 41 0C 1A F8").  The first byte of an 11-bit CAN frame is a
    three-nibble identifier, so it is expected to be three characters long.
    """
    out: List[int] = []
    for token in re.split(r"[\s,]+", (text or "").strip()):
        token = token.strip()
        if re.fullmatch(r"[0-9A-Fa-f]{3}", token):
            # 11-bit CAN id (7E8, 7E0, ...).  It is not part of the payload.
            continue
        if re.fullmatch(r"[0-9A-Fa-f]{2}", token):
            out.append(int(token, 16))
        elif re.fullmatch(r"[0-9A-Fa-f]{4,}", token) and len(token) % 2 == 0:
            out.extend(int(token[i:i + 2], 16) for i in range(0, len(token), 2))
    return out


def _payload_after_mode(byte_list: List[int], mode: int = 0x41) -> Optional[List[int]]:
    """Return the bytes following the 0x41 service byte (Mode 01 response)."""
    for i, b in enumerate(byte_list):
        if b == mode:
            return byte_list[i + 1:]
    return None


def parse_elm_response(text: str) -> Dict[str, Any]:
    """Classify an ELM327 text response.

    Returns a dict with ``ok``, ``status`` (``ok``/``searching``/error name),
    the raw cleaned text, decoded CAN frames, and any hex payload bytes.
    """
    raw = (text or "").replace("\r", "\n")
    cleaned = raw.replace(">", "").strip()
    upper = cleaned.upper()
    lines = [ln.strip() for ln in cleaned.split("\n") if ln.strip()]

    status = "ok"
    error = ""
    for line in lines:
        key = line.upper().rstrip(".")
        if key in _ELM_ERRORS:
            status = _ELM_ERRORS[key]
            error = line
            if status == "searching":
                # "SEARCHING..." is informational; a later payload may exist.
                status, error = ("ok", "") if len(lines) > 1 else ("timeout", line)
            else:
                return {"ok": False, "status": status, "error": error,
                        "raw": cleaned, "frames": [], "bytes": []}

    if not cleaned:
        return {"ok": False, "status": "timeout", "error": "empty response",
                "raw": cleaned, "frames": [], "bytes": []}

    frames = [ln for ln in lines if re.search(r"\b[0-9A-Fa-f]{3}\b", ln)]
    payload = _payload_after_mode(_hex_bytes(cleaned), 0x41)
    if payload is None:
        payload = _payload_after_mode(_hex_bytes(cleaned), 0x42)
    return {"ok": True, "status": status, "error": error, "raw": cleaned,
            "frames": frames, "bytes": payload or []}


def decode_pid_hex(text: str, pid: str) -> Dict[str, Any]:
    """Decode a Mode 01 PID response for a supported standard PID.

    ``text`` may include CAN frame IDs and echo text.  ``pid`` is a four
    character hex string such as ``"010C"`` (leading ``0x`` is accepted).

    Returns ``{"pid","key","label","unit","value","bytes","ok"}``.
    """
    pid = (pid or "").lower().replace("0x", "").replace(" ", "")
    info = PID_DEFS.get(pid)
    if not info:
        return {"ok": False, "pid": pid, "error": f"Unsupported PID {pid}", "value": None}

    parsed = parse_elm_response(text)
    if not parsed["ok"]:
        return {**parsed, "pid": pid, "key": info["key"], "value": None}

    payload = _payload_after_mode(_hex_bytes(text), 0x41)
    if not payload:
        # Some logs omit the 0x41 service byte and only contain data bytes.
        payload = _hex_bytes(text)
    if not payload:
        return {"ok": False, "pid": pid, "key": info["key"], "value": None,
                "error": "no payload bytes", "status": "no_data"}

    need = int(info["bytes"])
    # Ensure we have the PID echo (two bytes) followed by data.
    if len(payload) >= need + 2 and payload[0] == int(pid[-2:], 16) and payload[1] == int(pid[-1], 16):
        payload = payload[2:]
    if len(payload) < need:
        # Strip a possible PID echo before giving up.
        payload = _hex_bytes(text)[-need:]
    if len(payload) < need:
        return {"ok": False, "pid": pid, "key": info["key"], "value": None,
                "error": "short payload", "status": "no_data"}

    a = payload[0]
    b = payload[1] if need > 1 else 0
    try:
        value = info["decode"](a, b)
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "pid": pid, "key": info["key"], "value": None,
                "error": str(exc)}
    return {"ok": True, "status": "ok", "pid": pid, "key": info["key"],
            "label": info["label"], "unit": info["unit"], "value": value,
            "bytes": payload[:need]}


def decode_dtc_hex(text: str) -> List[str]:
    """Decode Mode 03 / Mode 07 DTC payloads into ``Pxxxx`` strings."""
    out: List[str] = []
    payload = _payload_after_mode(_hex_bytes(text), 0x43)
    if payload is None:
        payload = _payload_after_mode(_hex_bytes(text), 0x47)
        is_mode07 = payload is not None
    else:
        is_mode07 = False
    if payload:
        # Mode 03 prefixes the payload with the number of DTCs; Mode 07 does not.
        if not is_mode07 and len(payload) % 2 == 1 and 0 < payload[0] <= 0x7F:
            payload = payload[1:]
        elif not is_mode07 and len(payload) >= 1 and payload[0] * 2 == len(payload) - 1:
            payload = payload[1:]
        for i in range(0, len(payload) - 1, 2):
            a, b = payload[i], payload[i + 1]
            if a == 0 and b == 0:
                continue
            letter = "PCBU"[(a >> 6) & 0x03]
            out.append(f"{letter}{(a & 0x3F) >> 4:X}{a & 0x0F:X}{b >> 4:X}{b & 0x0F:X}")
    if not out:
        out = [m.group(1).upper() for m in _DTC_RE.finditer(text or "")]
    # De-duplicate while preserving order.
    return list(dict.fromkeys(out))
