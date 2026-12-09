"""
OBD2 Wi-Fi hardware / simulator service.

Connects to Wi-Fi ELM327 adapters over a direct TCP socket (default
192.168.0.10:35000), using the proven ELM327 Wi-Fi initialisation flow
(ATSP0 -> ATD -> ATE0 -> ATL0 -> ATH0 -> ATAT2 -> 0100 -> ATRV):
  * No Bluetooth / serial COM ports or baudrate probing
  * Timeout-bounded socket reads so flaky clones never hang or crash the server
  * Raw AT / hex console over the same open TCP socket
  * Realistic ICE & EV Simulators plus Test Data / CSV replay
"""
from __future__ import annotations

import logging
import math
import random
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import ev_service
import replay_service

log = logging.getLogger("obd_service")

# --------------------------------------------------------------------------
# Wi-Fi defaults & PID definitions
# --------------------------------------------------------------------------
DEFAULT_WIFI_HOST = ev_service.DEFAULT_WIFI_HOST
DEFAULT_WIFI_PORT = ev_service.DEFAULT_WIFI_PORT
TRANSPORT_TYPE = "wifi"

# key -> (OBD command name, label, unit, gauge min, gauge max)
LIVE_PIDS: Dict[str, tuple] = {
    "rpm": ("RPM", "Engine RPM", "rpm", 0, 7000),
    "coolant_temp": ("COOLANT_TEMP", "Coolant Temp", "°C", -40, 130),
    "stft_b1": ("SHORT_FUEL_TRIM_1", "Short-Term Fuel Trim B1", "%", -25, 25),
    "ltft_b1": ("LONG_FUEL_TRIM_1", "Long-Term Fuel Trim B1", "%", -25, 25),
    "maf": ("MAF", "MAF Airflow", "g/s", 0, 250),
    "map": ("INTAKE_PRESSURE", "Intake Manifold Pressure", "kPa", 0, 255),
    "throttle": ("THROTTLE_POS", "Throttle Position", "%", 0, 100),
    "voltage": ("CONTROL_MODULE_VOLTAGE", "Control Module Voltage", "V", 0, 16),
}

# Extra PIDs captured in a full-scan snapshot (only if the ECU supports them)
SNAPSHOT_EXTRA = [
    "SPEED", "ENGINE_LOAD", "INTAKE_TEMP", "TIMING_ADVANCE", "FUEL_STATUS",
    "SHORT_FUEL_TRIM_2", "LONG_FUEL_TRIM_2", "BAROMETRIC_PRESSURE",
    "O2_B1S1", "O2_B1S2", "O2_B2S1", "O2_S1_WR_VOLTAGE", "RUN_TIME",
    "FUEL_LEVEL", "AMBIANT_AIR_TEMP", "COMMANDED_EQUIV_RATIO",
    "CATALYST_TEMP_B1S1", "FUEL_RAIL_PRESSURE_DIRECT", "DISTANCE_W_MIL",
    "OBD_COMPLIANCE",
]

# Mode 02 freeze-frame PIDs -> Mode 01 PID name
FREEZE_PIDS: List[Tuple[str, str]] = [
    ("DTC_RPM", "RPM"),
    ("DTC_SPEED", "SPEED"),
    ("DTC_COOLANT_TEMP", "COOLANT_TEMP"),
    ("DTC_ENGINE_LOAD", "ENGINE_LOAD"),
    ("DTC_SHORT_FUEL_TRIM_1", "SHORT_FUEL_TRIM_1"),
    ("DTC_LONG_FUEL_TRIM_1", "LONG_FUEL_TRIM_1"),
    ("DTC_MAF", "MAF"),
    ("DTC_INTAKE_PRESSURE", "INTAKE_PRESSURE"),
    ("DTC_THROTTLE_POS", "THROTTLE_POS"),
    ("DTC_INTAKE_TEMP", "INTAKE_TEMP"),
    ("DTC_FUEL_STATUS", "FUEL_STATUS"),
]

_FUEL_STATUS_MAP = {
    0x01: "Open loop due to insufficient engine temperature",
    0x02: "Closed loop, using oxygen sensor feedback",
    0x04: "Open loop due to engine load OR fuel cut due to deceleration",
    0x08: "Open loop due to system failure",
    0x10: "Closed loop, using at least one oxygen sensor but there is a fault",
}

_OBD_COMPLIANCE_MAP = {
    1: "OBD-II as defined by the CARB",
    2: "OBD as defined by the EPA",
    3: "OBD and OBD-II",
    4: "OBD-I",
    5: "Not OBD compliant",
    6: "EOBD (Europe)",
    7: "EOBD and OBD-II",
    8: "EOBD and OBD",
    9: "EOBD, OBD and OBD-II",
    10: "JOBD (Japan)",
    11: "JOBD and OBD-II",
    12: "JOBD and EOBD",
    13: "JOBD, EOBD, and OBD-II",
}


def _decode_fuel_status(d: bytes) -> str:
    parts = [_FUEL_STATUS_MAP[b] for b in d[:2] if b in _FUEL_STATUS_MAP]
    return ", ".join(parts) if parts else f"0x{d[:2].hex().upper()}"


# SAE J1979 Mode 01 PID table: name -> (pid_int, min_bytes, unit, decoder(bytes))
PID_SPECS: Dict[str, Tuple[int, int, str, Callable[[bytes], Any]]] = {
    "FUEL_STATUS":               (0x03, 1, "",     _decode_fuel_status),
    "ENGINE_LOAD":               (0x04, 1, "%",    lambda d: round(d[0] * 100.0 / 255.0, 2)),
    "COOLANT_TEMP":              (0x05, 1, "°C",   lambda d: round(d[0] - 40.0, 2)),
    "SHORT_FUEL_TRIM_1":         (0x06, 1, "%",    lambda d: round((d[0] - 128) * 100.0 / 128.0, 2)),
    "LONG_FUEL_TRIM_1":          (0x07, 1, "%",    lambda d: round((d[0] - 128) * 100.0 / 128.0, 2)),
    "SHORT_FUEL_TRIM_2":         (0x08, 1, "%",    lambda d: round((d[0] - 128) * 100.0 / 128.0, 2)),
    "LONG_FUEL_TRIM_2":          (0x09, 1, "%",    lambda d: round((d[0] - 128) * 100.0 / 128.0, 2)),
    "INTAKE_PRESSURE":           (0x0B, 1, "kPa",  lambda d: round(float(d[0]), 2)),
    "RPM":                       (0x0C, 2, "rpm",  lambda d: round((d[0] * 256 + d[1]) / 4.0, 2)),
    "SPEED":                     (0x0D, 1, "km/h", lambda d: round(float(d[0]), 2)),
    "TIMING_ADVANCE":            (0x0E, 1, "°",    lambda d: round(d[0] / 2.0 - 64.0, 2)),
    "INTAKE_TEMP":               (0x0F, 1, "°C",   lambda d: round(d[0] - 40.0, 2)),
    "MAF":                       (0x10, 2, "g/s",  lambda d: round((d[0] * 256 + d[1]) / 100.0, 2)),
    "THROTTLE_POS":              (0x11, 1, "%",    lambda d: round(d[0] * 100.0 / 255.0, 2)),
    "O2_B1S1":                   (0x14, 2, "V",    lambda d: round(d[0] / 200.0, 3)),
    "O2_B1S2":                   (0x15, 2, "V",    lambda d: round(d[0] / 200.0, 3)),
    "O2_B2S1":                   (0x18, 2, "V",    lambda d: round(d[0] / 200.0, 3)),
    "OBD_COMPLIANCE":            (0x1C, 1, "",     lambda d: _OBD_COMPLIANCE_MAP.get(d[0], f"Code {d[0]}")),
    "RUN_TIME":                  (0x1F, 2, "s",    lambda d: d[0] * 256 + d[1]),
    "DISTANCE_W_MIL":            (0x21, 2, "km",   lambda d: d[0] * 256 + d[1]),
    "FUEL_RAIL_PRESSURE_DIRECT": (0x23, 2, "kPa",  lambda d: (d[0] * 256 + d[1]) * 10),
    "O2_S1_WR_VOLTAGE":          (0x24, 4, "V",    lambda d: round(((d[2] * 256 + d[3]) * 8.0) / 65536.0, 3)),
    "FUEL_LEVEL":                (0x2F, 1, "%",    lambda d: round(d[0] * 100.0 / 255.0, 2)),
    "BAROMETRIC_PRESSURE":       (0x33, 1, "kPa",  lambda d: round(float(d[0]), 2)),
    "CATALYST_TEMP_B1S1":        (0x3C, 2, "°C",   lambda d: round((d[0] * 256 + d[1]) / 10.0 - 40.0, 2)),
    "CONTROL_MODULE_VOLTAGE":    (0x42, 2, "V",    lambda d: round((d[0] * 256 + d[1]) / 1000.0, 3)),
    "COMMANDED_EQUIV_RATIO":     (0x44, 2, "ratio", lambda d: round((d[0] * 256 + d[1]) * 2.0 / 65536.0, 3)),
    "AMBIANT_AIR_TEMP":          (0x46, 1, "°C",   lambda d: round(d[0] - 40.0, 2)),
}

_PROTOCOL_MAP = {
    "0": "Automatic",
    "1": "SAE J1850 PWM",
    "2": "SAE J1850 VPW",
    "3": "ISO 9141-2",
    "4": "ISO 14230-4 (KWP 5BAUD)",
    "5": "ISO 14230-4 (KWP FAST)",
    "6": "ISO 15765-4 (CAN 11/500)",
    "7": "ISO 15765-4 (CAN 29/500)",
    "8": "ISO 15765-4 (CAN 11/250)",
    "9": "ISO 15765-4 (CAN 29/250)",
    "A": "SAE J1939 (CAN 29/250)",
    "B": "USER1 CAN (11/125)",
    "C": "USER2 CAN (11/50)",
}

_HEX_BYTE_RE = re.compile(r"^[0-9A-Fa-f]{2}$")
_HEX_EVEN_RE = re.compile(r"^[0-9A-Fa-f]{4,}$")


# --------------------------------------------------------------------------
# Direct Wi-Fi ELM327 OBD-II client (ICE Mode 01/02/03/04/07/0A)
# --------------------------------------------------------------------------
def _line_hex_bytes(line: str) -> List[int]:
    """Parse hex bytes from one ELM327 line (ATH0 or 3-char CAN header)."""
    out: List[int] = []
    for tok in re.split(r"[\s,]+", line.strip()):
        if not tok:
            continue
        if re.fullmatch(r"[0-9A-Fa-f]{3}", tok):
            continue  # 11-bit CAN header if headers happen to be on
        if _HEX_BYTE_RE.fullmatch(tok):
            out.append(int(tok, 16))
        elif _HEX_EVEN_RE.fullmatch(tok) and len(tok) % 2 == 0:
            out.extend(int(tok[i:i + 2], 16) for i in range(0, len(tok), 2))
    return out


def _clean_data_lines(lines: List[str]) -> List[str]:
    out: List[str] = []
    for ln in lines:
        u = ln.strip().upper()
        if not u or u.startswith("SEARCHING") or u.startswith("BUS INIT"):
            continue
        if any(u.startswith(err) for err in ev_service.ELM_ERRORS):
            continue
        out.append(ln.strip())
    return out


def _reassemble_ath0(lines: List[str]) -> List[bytes]:
    """Return a list of response byte streams from ATH0 single- or multi-frame lines."""
    clean = _clean_data_lines(lines)
    if not clean:
        return []
    if any(":" in ln for ln in clean):
        buf = bytearray()
        total: Optional[int] = None
        for ln in clean:
            compact = ln.replace(" ", "").upper()
            if ":" in compact:
                body = compact.split(":", 1)[1]
                if len(body) % 2 == 0 and re.fullmatch(r"[0-9A-F]+", body):
                    buf.extend(bytes.fromhex(body))
            elif re.fullmatch(r"[0-9A-F]{3}", compact):
                total = int(compact, 16)
        if buf:
            return [bytes(buf[:total] if total else buf)]
        return []
    streams: List[bytes] = []
    for ln in clean:
        bs = _line_hex_bytes(ln)
        if bs:
            streams.append(bytes(bs))
    return streams


def _extract_mode_payloads(lines: List[str], service_byte: int,
                           pid: Optional[int] = None, skip_after_pid: int = 0) -> List[bytes]:
    """Extract payloads matching service_byte (and optional pid) across responding ECUs."""
    found: List[bytes] = []
    for stream in _reassemble_ath0(lines):
        for i, b in enumerate(stream):
            if b != service_byte:
                continue
            rest = stream[i + 1:]
            if pid is not None:
                if not rest or rest[0] != pid:
                    continue
                rest = rest[1 + skip_after_pid:]
            found.append(rest)
            break
    return found


def _parse_supported_bitmap(payloads: List[bytes], base_pid: int) -> Set[int]:
    pids: Set[int] = set()
    for pl in payloads:
        if len(pl) < 4:
            continue
        bits = int.from_bytes(pl[:4], "big")
        for bit in range(32):
            if bits & (1 << (31 - bit)):
                pids.add(base_pid + bit + 1)
    return pids


def _decode_dtc_streams(lines: List[str], service_byte: int) -> List[Dict[str, str]]:
    """Decode Mode 03 (0x43), Mode 07 (0x47), or Mode 0A (0x4A) DTC responses."""
    seen: Set[str] = set()
    out: List[Dict[str, str]] = []
    for pl in _extract_mode_payloads(lines, service_byte):
        body = pl
        # CAN ISO-TP responses prefix DTC pairs with a 1-byte DTC count
        if body and (len(body) % 2 == 1 or (len(body) >= 3 and body[0] * 2 == len(body) - 1)):
            body = body[1:]
        for i in range(0, len(body) - 1, 2):
            b1, b2 = body[i], body[i + 1]
            if b1 == 0 and b2 == 0:
                continue
            code = ev_service.decode_dtc_bytes(b1, b2)
            if code not in seen:
                seen.add(code)
                out.append({"code": code, "description": ev_service.dtc_description(code)})
    return out


class WifiOBDClient:
    """Direct Wi-Fi ELM327 ICE OBD-II client using the ELM327.py init sequence."""

    def __init__(self, sock: Any, endpoint: str, banner: str) -> None:
        self.sock = sock
        self.link = ev_service.ELMLink(sock)
        self.endpoint = endpoint
        self.banner = banner
        self.protocol: Optional[str] = None
        self.supported_pids: Set[int] = set()
        self.init_log: List[str] = []
        self.car_connected: bool = False

    def initialise(self) -> bool:
        """Run the proven ELM327.py Wi-Fi init sequence and probe vehicle ECU (0100)."""
        L = self.link
        # Matches ~/ELM327-Wifi-OBDII-Adapter-with-Python/ELM327.py (no ATZ, no baudrate change)
        for cmd in ("ATSP0", "ATD", "ATE0", "ATL0", "ATH0", "ATAT2"):
            r = L.cmd(cmd, 2.0)
            self.init_log.append(f"{cmd} -> {' '.join(r) or '(none)'}")

        # Trigger protocol negotiation & read supported PIDs 0x01..0x20
        r0100 = L.cmd("0100", 12.0)
        self.init_log.append(f"0100 -> {' | '.join(r0100) or '(none)'}")
        payloads = _extract_mode_payloads(r0100, 0x41, 0x00)

        # Read negotiated protocol
        dp = " ".join(L.cmd("ATDP", 2.0)).strip()
        dpn = " ".join(L.cmd("ATDPN", 2.0)).strip().upper()
        if dp and not any(dp.upper().startswith(e) for e in ev_service.ELM_ERRORS):
            self.protocol = dp
        else:
            code = dpn.lstrip("A")
            self.protocol = _PROTOCOL_MAP.get(code, dpn or "Automatic")
        self.init_log.append(f"ATDPN -> {dpn or '(none)'} ({self.protocol})")

        # Battery voltage check (ATRV)
        rv = " ".join(L.cmd("ATRV", 2.0)).strip()
        self.init_log.append(f"ATRV -> {rv or '(none)'}")

        if not payloads:
            self.car_connected = False
            return False

        self.car_connected = True
        self.supported_pids = _parse_supported_bitmap(payloads, 0x00)
        if 0x20 in self.supported_pids:
            p20 = _extract_mode_payloads(L.cmd("0120", 4.0), 0x41, 0x20)
            self.supported_pids |= _parse_supported_bitmap(p20, 0x20)
        if 0x40 in self.supported_pids:
            p40 = _extract_mode_payloads(L.cmd("0140", 4.0), 0x41, 0x40)
            self.supported_pids |= _parse_supported_bitmap(p40, 0x40)
        return True

    def read_atrv(self) -> Dict[str, Any]:
        try:
            txt = " ".join(self.link.cmd("ATRV", 2.0))
            m = re.search(r"(\d+(?:\.\d+)?)", txt)
            if m:
                return {"value": round(float(m.group(1)), 2), "unit": "V"}
        except Exception as e:
            log.warning("ATRV failed: %s", e)
        return {"value": None, "unit": "V"}

    def query_pid(self, name: str, mode: int = 1, force: bool = False) -> Dict[str, Any]:
        spec = PID_SPECS.get(name)
        if spec is None:
            return {"value": None, "unit": ""}
        pid_num, min_len, unit, decoder = spec
        if mode == 1 and not force and self.supported_pids and pid_num not in self.supported_pids:
            if name == "CONTROL_MODULE_VOLTAGE":
                return self.read_atrv()
            return {"value": None, "unit": unit, "unsupported": True}
        cmd = f"01{pid_num:02X}" if mode == 1 else f"02{pid_num:02X}00"
        service_resp = 0x41 if mode == 1 else 0x42
        skip = 0 if mode == 1 else 1  # Mode 02 includes frame number byte after PID
        try:
            lines = self.link.cmd(cmd, 3.0)
            payloads = _extract_mode_payloads(lines, service_resp, pid_num, skip_after_pid=skip)
            for pl in payloads:
                if len(pl) >= min_len:
                    return {"value": decoder(pl), "unit": unit}
            if mode == 1 and name == "CONTROL_MODULE_VOLTAGE":
                return self.read_atrv()
            return {"value": None, "unit": unit}
        except Exception as e:
            log.warning("PID %s (%s) failed: %s", name, cmd, e)
            return {"value": None, "unit": unit, "error": str(e)}

    def read_status(self) -> Tuple[Optional[bool], Optional[int]]:
        lines = self.link.cmd("0101", 3.0)
        payloads = _extract_mode_payloads(lines, 0x41, 0x01)
        if payloads and len(payloads[0]) >= 1:
            b0 = payloads[0][0]
            return bool(b0 & 0x80), int(b0 & 0x7F)
        return None, None

    def read_dtcs(self, mode: str) -> List[Dict[str, str]]:
        service_byte = int(mode, 16) + 0x40
        lines = self.link.cmd(mode, 5.0)
        return _decode_dtc_streams(lines, service_byte)

    def read_freeze_dtc(self) -> Optional[Dict[str, str]]:
        lines = self.link.cmd("020200", 3.0)
        payloads = _extract_mode_payloads(lines, 0x42, 0x02, skip_after_pid=1)
        if not payloads:
            # Some ECUs accept 0202 without frame byte
            lines = self.link.cmd("0202", 3.0)
            payloads = _extract_mode_payloads(lines, 0x42, 0x02, skip_after_pid=1)
        if payloads and len(payloads[0]) >= 2:
            b1, b2 = payloads[0][0], payloads[0][1]
            if b1 or b2:
                code = ev_service.decode_dtc_bytes(b1, b2)
                if code != "P0000":
                    return {"code": code, "description": ev_service.dtc_description(code)}
        return None

    def clear_dtcs(self) -> Dict[str, Any]:
        lines = self.link.cmd("04", 5.0)
        joined = " ".join(lines).upper()
        if any(joined.startswith(e) for e in ev_service.ELM_ERRORS):
            return {"ok": False, "error": f"Clear DTC rejected: {joined}"}
        return {"ok": True, "message": "CLEAR_DTC (Mode 04) sent.", "raw": lines}

    def close(self) -> None:
        self.sock.close()


# --------------------------------------------------------------------------
# Simulator
# --------------------------------------------------------------------------
class Simulator:
    """Generates a believable 'lean + misfire' vehicle at idle."""

    STORED = [
        ("P0171", "System Too Lean (Bank 1)"),
        ("P0300", "Random/Multiple Cylinder Misfire Detected"),
    ]
    PENDING = [("P0174", "System Too Lean (Bank 2)")]

    def __init__(self) -> None:
        self.t0 = time.time()
        self.cleared = False

    def _t(self) -> float:
        return time.time() - self.t0

    def live(self) -> Dict[str, Dict[str, Any]]:
        t = self._t()
        n = random.uniform
        stumble = -random.uniform(40, 120) if random.random() < 0.12 else 0
        rpm = 745 + 25 * math.sin(t / 3) + n(-15, 15) + stumble
        coolant = min(91.0, 22 + t * 1.6) + n(-0.3, 0.3)
        stft = 9.5 + 3.5 * math.sin(t / 1.7) + n(-1.5, 1.5)
        ltft = 13.3 + n(-0.4, 0.4) if not self.cleared else 2.0 + n(-0.4, 0.4)
        maf = 2.65 + 0.15 * math.sin(t / 3) + n(-0.08, 0.08)
        mapk = 33 + 1.5 * math.sin(t / 2.3) + n(-0.6, 0.6)
        thr = 14.9 + n(-0.3, 0.3)
        volt = 14.15 + n(-0.08, 0.08)
        vals = {
            "rpm": rpm, "coolant_temp": coolant, "stft_b1": stft, "ltft_b1": ltft,
            "maf": maf, "map": mapk, "throttle": thr, "voltage": volt,
        }
        out = {}
        for k, (_, label, unit, lo, hi) in LIVE_PIDS.items():
            out[k] = {"label": label, "value": round(vals[k], 2), "unit": unit,
                      "min": lo, "max": hi}
        return out

    def snapshot_extra(self) -> Dict[str, Dict[str, Any]]:
        n = random.uniform
        return {
            "SPEED": {"value": 0, "unit": "km/h"},
            "ENGINE_LOAD": {"value": round(22 + n(-1, 1), 1), "unit": "%"},
            "INTAKE_TEMP": {"value": round(31 + n(-0.5, 0.5), 1), "unit": "°C"},
            "TIMING_ADVANCE": {"value": round(11 + n(-2, 2), 1), "unit": "°"},
            "FUEL_STATUS": {"value": "Closed loop, using oxygen sensor feedback", "unit": ""},
            "SHORT_FUEL_TRIM_2": {"value": round(8.6 + n(-2, 2), 1), "unit": "%"},
            "LONG_FUEL_TRIM_2": {"value": round(11.7 + n(-0.4, 0.4), 1), "unit": "%"},
            "BAROMETRIC_PRESSURE": {"value": 99, "unit": "kPa"},
            "O2_B1S1": {"value": round(0.12 + n(0, 0.25), 3), "unit": "V"},
            "O2_B1S2": {"value": round(0.62 + n(-0.03, 0.03), 3), "unit": "V"},
            "RUN_TIME": {"value": int(self._t()) + 412, "unit": "s"},
            "FUEL_LEVEL": {"value": 58.4, "unit": "%"},
            "AMBIANT_AIR_TEMP": {"value": 21, "unit": "°C"},
            "COMMANDED_EQUIV_RATIO": {"value": 1.0, "unit": "ratio"},
            "DISTANCE_W_MIL": {"value": 187, "unit": "km"},
            "OBD_COMPLIANCE": {"value": "OBD-II as defined by the CARB", "unit": ""},
        }

    def freeze_frame(self) -> Dict[str, Any]:
        if self.cleared:
            return {"dtc": None, "data": {}}
        return {
            "dtc": {"code": "P0171", "description": "System Too Lean (Bank 1)"},
            "data": {
                "DTC_RPM": {"value": 2140, "unit": "rpm"},
                "DTC_SPEED": {"value": 64, "unit": "km/h"},
                "DTC_COOLANT_TEMP": {"value": 88, "unit": "°C"},
                "DTC_ENGINE_LOAD": {"value": 34.5, "unit": "%"},
                "DTC_SHORT_FUEL_TRIM_1": {"value": 11.7, "unit": "%"},
                "DTC_LONG_FUEL_TRIM_1": {"value": 18.0, "unit": "%"},
                "DTC_MAF": {"value": 9.8, "unit": "g/s"},
                "DTC_INTAKE_PRESSURE": {"value": 41, "unit": "kPa"},
                "DTC_THROTTLE_POS": {"value": 19.2, "unit": "%"},
                "DTC_FUEL_STATUS": {"value": "Closed loop", "unit": ""},
            },
        }

    def raw(self, cmd: str) -> str:
        c = cmd.upper().replace(" ", "")
        table = {
            "ATZ": "ELM327 v1.5", "ATI": "ELM327 v1.5", "AT@1": "OBDII to RS232 Interpreter",
            "ATRV": f"{14.1 + random.uniform(-0.1, 0.1):.1f}V",
            "ATDP": "AUTO, ISO 15765-4 (CAN 11/500)", "ATDPN": "A6",
            "0100": "41 00 BE 3F A8 13",
            "010C": "41 0C 0B A4", "0105": "41 05 82",
            "0902": "7E8 10 14 49 02 01 31 46 54\n7E8 21 46 57 31 45 54 34 45\n7E8 22 46 41 31 32 33 34 35",
            "03": "" if self.cleared else "43 02 01 71 03 00",
            "07": "" if self.cleared else "47 01 01 74",
            "04": "44",
            "220101": "7EC 10 3E 62 01 01 FF F7 E7\n7EC 21 FF 9A 00 00 00 00 00\n"
                      "7EC 22 00 0F 1C 1A 0E 3A 11\n7EC 23 0F 0E 0F 0E 00 00 3C\n7EC 24 2E C9 00 00 8F 00 00",
        }
        if c in ("03", "07") and table[c] == "":
            return "NO DATA"
        if c in table:
            return table[c]
        if c.startswith("AT"):
            return "OK"
        if re.fullmatch(r"[0-9A-F]+", c):
            return "NO DATA"
        return "?"


# --------------------------------------------------------------------------
# Main service
# --------------------------------------------------------------------------
class OBDService:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.mode = "disconnected"  # disconnected | simulator | obd | ev | raw | test_data
        self.wifi_obd: Optional[WifiOBDClient] = None
        self.wifi_sock: Optional[Any] = None
        self.sim: Optional[Simulator] = None
        self.port: Optional[str] = None      # "host:port" for Wi-Fi, or SIMULATOR / TEST DATA
        self.host: Optional[str] = None
        self.tcp_port: Optional[int] = None
        self.protocol: Optional[str] = None
        self.message: str = "Not connected"
        self.ev: Optional[ev_service.EVController] = None
        self.replay: Optional[replay_service.ReplayController] = None

    # ---------------- Wi-Fi targets ----------------
    @staticmethod
    def list_ports(probe: bool = False) -> List[Dict[str, Any]]:
        """List known Wi-Fi ELM327 endpoints (optionally probing TCP reachability)."""
        targets: List[Dict[str, Any]] = []
        for host, tcp_port, desc in ev_service.COMMON_WIFI_TARGETS:
            reachable = ev_service.probe_wifi_target(host, tcp_port, timeout=0.35) if probe else None
            targets.append({
                "device": f"{host}:{tcp_port}",
                "host": host,
                "port": tcp_port,
                "description": desc,
                "transport": TRANSPORT_TYPE,
                "reachable": reachable,
            })
        return targets

    # ---------------- status ----------------
    def status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "connected": self.mode != "disconnected",
            "transport": TRANSPORT_TYPE,
            "port": self.port,
            "host": self.host,
            "tcp_port": self.tcp_port,
            "protocol": self.protocol,
            "message": self.message,
            "car_connected": self.mode in ("simulator", "obd", "ev", "test_data"),
            "vehicle_type": "ev" if self.ev else "ice",
            "ev_profile": ({"id": self.ev.p.get("id"), "name": self.ev.p.get("name"),
                            "confidence": self.ev.p.get("confidence")} if self.ev else None),
            "test_data": self.replay.info() if self.replay else None,
        }

    # ---------------- connect / disconnect ----------------
    def connect(self, port: Optional[str] = None, simulator: bool = False,
                vehicle_type: str = "ice", ev_profile: Optional[str] = None,
                test_data: bool = False, scenario: Optional[str] = None,
                dataset: Optional[str] = None, csv_text: Optional[str] = None,
                csv_name: Optional[str] = None, host: Optional[str] = None,
                tcp_port: Optional[int] = None) -> Dict[str, Any]:
        with self.lock:
            self.disconnect()
            if test_data or scenario or dataset or csv_text is not None:
                return self._connect_test_data(scenario, dataset, csv_text, csv_name)
            target = (host or "").strip() or (port or "").strip()
            if vehicle_type == "ev":
                return self._connect_ev(target, tcp_port, simulator, ev_profile)
            if simulator:
                self.sim = Simulator()
                self.mode = "simulator"
                self.port = "SIMULATOR"
                self.protocol = "ISO 15765-4 (CAN 11/500) [simulated]"
                self.message = "Demo / Simulator mode active"
                return self.status()

            if not target:
                self.message = f"No Wi-Fi ELM327 host specified (default {DEFAULT_WIFI_HOST}:{DEFAULT_WIFI_PORT})"
                return {**self.status(), "error": self.message}

            try:
                resolved_host, resolved_port = ev_service.parse_wifi_endpoint(target, tcp_port)
            except ValueError as e:
                self.message = str(e)
                return {**self.status(), "error": self.message}

            try:
                sock, endpoint, banner = ev_service.connect_wifi_elm(resolved_host, resolved_port, timeout=5.0)
            except Exception as e:
                log.warning("Wi-Fi ELM327 connect error (%s:%s): %s", resolved_host, resolved_port, e)
                self.mode = "disconnected"
                self.message = str(e)
                return {**self.status(), "error": self.message}

            client = WifiOBDClient(sock, endpoint, banner)
            try:
                car_ok = client.initialise()
            except Exception as e:
                log.warning("Wi-Fi ELM327 init error: %s", e)
                sock.close()
                self.mode = "disconnected"
                self.message = f"Wi-Fi ELM327 init failed on {endpoint}: {e}"
                return {**self.status(), "error": self.message}

            self.wifi_sock = sock
            self.host = resolved_host
            self.tcp_port = resolved_port
            self.port = endpoint
            self.protocol = client.protocol

            if car_ok:
                self.wifi_obd = client
                self.mode = "obd"
                self.message = f"Connected via Wi-Fi {endpoint} ({banner} · {self.protocol})"
                return {**self.status(), "banner": banner, "init": client.init_log}

            # Adapter answered ATI over Wi-Fi, but vehicle ECU did not answer 0100 (ignition off / non-OBD)
            self.wifi_obd = None
            self.mode = "raw"
            self.protocol = None
            self.message = (f"Wi-Fi ELM327 found at {endpoint} ({banner}) but vehicle ECU did not respond. "
                            "Raw console available (turn ignition ON and reconnect for OBD).")
            return {**self.status(), "banner": banner, "init": client.init_log, "warning": self.message}

    def _connect_ev(self, target: str, tcp_port: Optional[int], simulator: bool,
                    profile_id: Optional[str]) -> Dict[str, Any]:
        profiles = ev_service.load_profiles()
        prof = profiles.get(profile_id or "") or profiles.get("generic_ev")
        if not prof or prof.get("error"):
            self.message = f"EV profile '{profile_id}' not found or invalid: {prof and prof.get('error')}"
            return {**self.status(), "error": self.message}
        if simulator:
            self.sim = Simulator()
            self.ev = ev_service.EVController(prof, simulator=ev_service.EVSimulator(prof))
            self.mode = "simulator"
            self.port = "SIMULATOR"
            self.protocol = f"EV simulator · {prof['name']}"
            self.message = f"EV Simulator active ({prof['name']})"
            return self.status()
        if not target:
            self.message = f"No Wi-Fi ELM327 host specified (default {DEFAULT_WIFI_HOST}:{DEFAULT_WIFI_PORT})"
            return {**self.status(), "error": self.message}
        try:
            resolved_host, resolved_port = ev_service.parse_wifi_endpoint(target, tcp_port)
            ctrl, info = ev_service.connect_ev(resolved_host, resolved_port, prof)
        except Exception as e:
            log.warning("EV Wi-Fi connect failed: %s", e)
            self.message = f"EV Wi-Fi connect failed: {e}"
            return {**self.status(), "error": self.message}
        self.ev = ctrl
        self.wifi_sock = ctrl.session.link.ser
        self.mode = "ev"
        self.host = resolved_host
        self.tcp_port = resolved_port
        self.port = info.get("endpoint") or f"{resolved_host}:{resolved_port}"
        self.protocol = f"ATSP{prof['protocol']} · {prof['name']}"
        self.message = f"EV Wi-Fi mode on {self.port} ({info.get('banner')})"
        out = {**self.status(), "init": info.get("init"), "test_request": info.get("test_request")}
        if info.get("warning"):
            out["warning"] = info["warning"]
        return out

    def _connect_test_data(self, scenario: Optional[str] = None, dataset: Optional[str] = None,
                           csv_text: Optional[str] = None, csv_name: Optional[str] = None) -> Dict[str, Any]:
        """Switch the service into Test Data / CSV replay mode."""
        ctrl = replay_service.ReplayController()
        ctrl.lock = self.lock
        try:
            if csv_text is not None:
                ctrl.load_csv_text(csv_text, csv_name or "uploaded.csv")
            elif dataset:
                ctrl.load_external_dataset(dataset)
            else:
                ctrl.load_scenario(scenario or "healthy_baseline")
        except Exception as e:
            log.warning("Test data load failed: %s", e)
            self.replay = None
            self.mode = "disconnected"
            self.message = f"Test data load failed: {e}"
            return {**self.status(), "error": self.message}

        self.replay = ctrl
        self.mode = "test_data"
        self.port = "TEST DATA"
        self.protocol = f"CSV replay · {ctrl.label}"
        self.message = f"Test Data mode: {ctrl.label} ({len(ctrl.rows)} rows). Press Play to stream."
        return {**self.status(), "test_data": ctrl.info(), "scan": ctrl.snapshot()}

    # ---------------- test data control ----------------
    def load_test_data(self, scenario: Optional[str] = None, dataset: Optional[str] = None,
                       csv_text: Optional[str] = None, csv_name: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            self.disconnect()
            return self._connect_test_data(scenario, dataset, csv_text, csv_name)

    def replay_control(self, action: str, index: Optional[int] = None) -> Dict[str, Any]:
        with self.lock:
            if self.mode != "test_data" or self.replay is None:
                return {"error": "Test Data mode is not active. Load a scenario or CSV log first."}
            return self.replay.control(action, index)

    def replay_scan(self) -> Dict[str, Any]:
        with self.lock:
            if self.mode != "test_data" or self.replay is None:
                return {"error": "Test Data mode is not active."}
            return self.replay.snapshot()

    def replay_info(self) -> Dict[str, Any]:
        with self.lock:
            if self.replay is None:
                return {}
            return self.replay.info()

    def disconnect(self) -> Dict[str, Any]:
        with self.lock:
            self.ev = None
            self.replay = None
            try:
                if self.wifi_obd is not None:
                    self.wifi_obd.close()
            except Exception:
                pass
            try:
                if self.wifi_sock is not None:
                    self.wifi_sock.close()
            except Exception:
                pass
            self.wifi_obd = None
            self.wifi_sock = None
            self.sim = None
            self.mode = "disconnected"
            self.port = self.host = self.protocol = None
            self.tcp_port = None
            self.message = "Not connected"
            return self.status()

    # ---------------- queries ----------------
    def _require_car(self) -> Optional[str]:
        if self.mode not in ("simulator", "obd", "ev", "test_data"):
            return "Not connected to a vehicle (connect to a Wi-Fi ELM327 adapter or enable Simulator/Test Data mode)."
        return None

    def read_live(self) -> Dict[str, Any]:
        with self.lock:
            err = self._require_car()
            if err:
                return {"error": err, "pids": {}, "ts": time.time()}
            if self.replay:
                return self.replay.live(advance=True)
            if self.ev:
                return self.ev.live()
            if self.mode == "simulator":
                return {"vehicle_type": "ice", "pids": self.sim.live(), "ts": time.time()}
            if self.wifi_obd is None:
                return {"error": "Wi-Fi OBD client not initialized", "pids": {}, "ts": time.time()}
            pids = {}
            for k, (name, label, unit, lo, hi) in LIVE_PIDS.items():
                v = self.wifi_obd.query_pid(name)
                pids[k] = {"label": label, "value": v["value"],
                           "unit": v.get("unit") or unit, "min": lo, "max": hi}
            return {"vehicle_type": "ice", "pids": pids, "ts": time.time()}

    def full_scan(self) -> Dict[str, Any]:
        with self.lock:
            err = self._require_car()
            if err:
                return {"error": err}
            ts = datetime.now().isoformat(timespec="seconds")
            if self.replay:
                return self.replay.snapshot()
            if self.ev:
                return self.ev.full_scan()
            if self.mode == "simulator":
                s = self.sim
                stored = [] if s.cleared else [{"code": c, "description": d} for c, d in s.STORED]
                pending = [] if s.cleared else [{"code": c, "description": d} for c, d in s.PENDING]
                live = {k: {"label": v["label"], "value": v["value"], "unit": v["unit"]}
                        for k, v in s.live().items()}
                return {
                    "timestamp": ts, "source": "simulator", "vehicle_type": "ICE", "protocol": self.protocol,
                    "mil_on": bool(stored), "dtc_count": len(stored),
                    "stored_dtcs": stored, "pending_dtcs": pending, "permanent_dtcs": [],
                    "freeze_frame": s.freeze_frame(),
                    "live_pids": live, "extra_pids": s.snapshot_extra(),
                }

            client = self.wifi_obd
            if client is None:
                return {"error": "Wi-Fi OBD client not initialized"}
            result: Dict[str, Any] = {"timestamp": ts, "source": "vehicle", "vehicle_type": "ICE",
                                      "protocol": self.protocol, "errors": []}
            # Monitor status / MIL (Mode 01 PID 01)
            try:
                mil, cnt = client.read_status()
                if mil is not None:
                    result["mil_on"] = mil
                    result["dtc_count"] = cnt
            except Exception as e:
                result["errors"].append(f"STATUS: {e}")
            # Mode 03 stored
            try:
                result["stored_dtcs"] = client.read_dtcs("03")
            except Exception as e:
                result["stored_dtcs"] = []
                result["errors"].append(f"Mode 03: {e}")
            # Mode 07 pending
            try:
                result["pending_dtcs"] = client.read_dtcs("07")
            except Exception as e:
                result["pending_dtcs"] = []
                result["errors"].append(f"Mode 07: {e}")
            # Mode 0A permanent
            try:
                result["permanent_dtcs"] = client.read_dtcs("0A")
            except Exception as e:
                result["permanent_dtcs"] = []
                result["errors"].append(f"Mode 0A: {e}")
            # Mode 02 freeze frame
            ff: Dict[str, Any] = {"dtc": None, "data": {}}
            try:
                ff["dtc"] = client.read_freeze_dtc()
            except Exception as e:
                result["errors"].append(f"Mode 02: {e}")
            if ff["dtc"]:
                for ff_key, base_name in FREEZE_PIDS:
                    v = client.query_pid(base_name, mode=2, force=True)
                    if v.get("value") is not None:
                        ff["data"][ff_key] = v
            result["freeze_frame"] = ff
            # Live snapshot
            live = {}
            for k, (name, label, unit, _, _) in LIVE_PIDS.items():
                v = client.query_pid(name)
                live[k] = {"label": label, "value": v["value"], "unit": v.get("unit") or unit}
            result["live_pids"] = live
            extra = {}
            for name in SNAPSHOT_EXTRA:
                v = client.query_pid(name)
                if v.get("value") is not None:
                    extra[name] = v
            result["extra_pids"] = extra
            return result

    def clear_dtcs(self) -> Dict[str, Any]:
        with self.lock:
            err = self._require_car()
            if err:
                return {"ok": False, "error": err}
            if self.replay:
                return self.replay.clear_dtcs()
            if self.ev:
                return self.ev.clear()
            if self.mode == "simulator":
                self.sim.cleared = True
                return {"ok": True, "message": "Simulated DTCs cleared (Mode 04)."}
            if self.wifi_obd is None:
                return {"ok": False, "error": "Wi-Fi OBD client not initialized"}
            try:
                return self.wifi_obd.clear_dtcs()
            except Exception as e:
                return {"ok": False, "error": f"Clear failed: {e}"}

    # ---------------- raw console ----------------
    def raw_command(self, cmd: str, timeout: float = 5.0) -> Dict[str, Any]:
        cmd = (cmd or "").strip()
        if not cmd:
            return {"ok": False, "error": "Empty command"}
        if len(cmd) > 64 or not re.fullmatch(r"[A-Za-z0-9 @.#:,=+-]+", cmd):
            return {"ok": False, "error": "Invalid characters in command"}
        with self.lock:
            if self.mode == "test_data":
                return {"ok": True, "command": cmd,
                        "response": "TEST DATA MODE - no physical adapter. Use the replay controls or load another scenario."}
            if self.mode == "simulator":
                time.sleep(0.05)
                return {"ok": True, "command": cmd, "response": self.sim.raw(cmd)}
            sock = self.wifi_sock
            if sock is None or not getattr(sock, "is_open", False):
                return {"ok": False, "error": "No open Wi-Fi connection. Connect to an ELM327 adapter first."}
            try:
                link = self.ev.session.link if (self.ev and self.ev.session) else ev_service.ELMLink(sock)
                lines = link.cmd(cmd, timeout=timeout)
                resp = "\n".join(lines) if lines else "(no response / timeout)"
                if self.ev and self.ev.session:
                    self.ev.session.link.state.clear()  # user may have changed headers; resend before next poll
                return {"ok": True, "command": cmd, "response": resp}
            except Exception as e:
                return {"ok": False, "error": f"Wi-Fi socket error: {e}"}


service = OBDService()
