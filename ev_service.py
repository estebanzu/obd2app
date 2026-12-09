"""
Electric-vehicle (EV) diagnostics engine.

EVs mostly ignore the emissions OBD-II PIDs that python-OBD relies on, so this
module talks to the ELM327 directly and speaks the manufacturer-specific
protocols EVs actually use:

  * UDS / KWP "Mode 21/22" requests to a specific module (e.g. Hyundai BMS 7E4 -> 7EC)
  * ISO-TP multi-frame reassembly (with custom flow-control headers, 11/29-bit CAN)
  * Passive CAN monitoring (ATMA with a receive filter) for cars like Tesla that
    broadcast battery data instead of answering requests
  * UDS 0x19 DTC reads and 0x14 clears per module, plus generic Mode 03/07/04

What to poll and how to decode it lives in JSON files under ev_profiles/,
using Torque-Pro style formulas (A = first data byte, B = second, ... AA, AB...).
Drop your own profile JSON in that folder to add a vehicle.
"""
from __future__ import annotations

import ast
import json
import logging
import math
import operator
import random
import re
import select
import socket
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

log = logging.getLogger("ev_service")

PROFILE_DIR = Path(__file__).resolve().parent / "ev_profiles"

# --------------------------------------------------------------------------
# Standard "roles" -> drive the EV dashboard gauges regardless of make.
# --------------------------------------------------------------------------
ROLES: Dict[str, Dict[str, Any]] = {
    "soc":            {"label": "State of Charge", "unit": "%", "min": 0, "max": 100},
    "soc_display":    {"label": "SOC (Dash Display)", "unit": "%", "min": 0, "max": 100},
    "soh":            {"label": "State of Health", "unit": "%", "min": 0, "max": 100},
    "pack_voltage":   {"label": "HV Pack Voltage", "unit": "V", "min": 0, "max": 450},
    "pack_current":   {"label": "HV Pack Current", "unit": "A", "min": -300, "max": 300},
    "power":          {"label": "Battery Power", "unit": "kW", "min": -150, "max": 250},
    "batt_temp_max":  {"label": "Battery Temp Max", "unit": "°C", "min": -20, "max": 60},
    "batt_temp_min":  {"label": "Battery Temp Min", "unit": "°C", "min": -20, "max": 60},
    "cell_v_max":     {"label": "Cell Voltage Max", "unit": "V", "min": 2.5, "max": 4.3},
    "cell_v_min":     {"label": "Cell Voltage Min", "unit": "V", "min": 2.5, "max": 4.3},
    "cell_delta":     {"label": "Cell Imbalance (Δ)", "unit": "mV", "min": 0, "max": 150},
    "aux_voltage":    {"label": "12V Aux Battery", "unit": "V", "min": 8, "max": 16},
}
GAUGE_ROLES = ["soc", "soh", "pack_voltage", "pack_current", "power",
               "batt_temp_max", "batt_temp_min", "cell_delta", "aux_voltage"]

# SAE J2012 hybrid / EV codes missing from python-OBD's table
EV_DTC_DESCRIPTIONS = {
    "P0A0A": "High Voltage System Interlock Circuit",
    "P0A1F": "Battery Energy Control Module",
    "P0A7F": "Hybrid/EV Battery Pack Deterioration",
    "P0A80": "Replace Hybrid/EV Battery Pack",
    "P0A94": "DC/DC Converter Performance",
    "P0A9C": "Hybrid/EV Battery Temperature Sensor A Range/Performance",
    "P0AA1": "Hybrid/EV Battery Positive Contactor Circuit Stuck Closed",
    "P0AA4": "Hybrid/EV Battery Negative Contactor Circuit Stuck Closed",
    "P0AA6": "Hybrid/EV Battery Voltage System Isolation Fault",
    "P0AFA": "Hybrid/EV Battery System Voltage Low",
    "P0AFB": "Hybrid/EV Battery System Voltage High",
}


def dtc_description(code: str) -> str:
    base = code.split("-")[0]
    if base in EV_DTC_DESCRIPTIONS:
        return EV_DTC_DESCRIPTIONS[base]
    try:
        from obd.codes import DTC
        d = DTC.get(base)
        if d:
            return d
    except Exception:
        pass
    return "Manufacturer-specific code (look up in service information)"


def decode_dtc_bytes(b1: int, b2: int) -> str:
    letter = "PCBU"[(b1 >> 6) & 0x03]
    return f"{letter}{(b1 >> 4) & 0x03}{b1 & 0x0F:X}{b2:02X}"


# --------------------------------------------------------------------------
# Safe Torque-style formula evaluator
# --------------------------------------------------------------------------
_BIN = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
        ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod,
        ast.LShift: operator.lshift, ast.RShift: operator.rshift, ast.BitAnd: operator.and_,
        ast.BitOr: operator.or_, ast.BitXor: operator.xor, ast.Pow: operator.pow}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos, ast.Invert: operator.invert}


def _signed(bits: int) -> Callable[[float], int]:
    def f(x):
        x = int(x) & ((1 << bits) - 1)
        return x - (1 << bits) if x & (1 << (bits - 1)) else x
    return f


_FUNCS = {"Signed": _signed(8), "signed": _signed(8), "int8": _signed(8), "int16": _signed(16),
          "int24": _signed(24), "int32": _signed(32), "min": min, "max": max, "abs": abs, "round": round}


def letter_index(name: str) -> Optional[int]:
    """Torque notation: A=0 .. Z=25, AA=26 .. AZ=51, BA=52 ..."""
    n = name.upper()
    if not re.fullmatch(r"[A-Z]{1,2}", n):
        return None
    if len(n) == 1:
        return ord(n) - 65
    return (ord(n[0]) - 64) * 26 + (ord(n[1]) - 65)


class FormulaError(ValueError):
    pass


_formula_cache: Dict[str, ast.Expression] = {}


def eval_formula(expr: str, data: bytes) -> Optional[float]:
    tree = _formula_cache.get(expr)
    if tree is None:
        try:
            tree = ast.parse(expr, mode="eval")
        except SyntaxError as e:
            raise FormulaError(f"Bad formula '{expr}': {e}")
        _formula_cache[expr] = tree

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN:
            lhs, rhs = ev(node.left), ev(node.right)
            if isinstance(node.op, ast.Pow):
                if abs(rhs) > 32 or abs(lhs) > 1e6:
                    raise FormulaError(f"Power operand out of bounds in '{expr}'")
            if type(node.op) in (ast.LShift, ast.RShift, ast.BitAnd, ast.BitOr, ast.BitXor):
                lhs, rhs = int(lhs), int(rhs)
                if type(node.op) in (ast.LShift, ast.RShift) and (rhs < 0 or rhs > 64):
                    raise FormulaError(f"Bit shift out of bounds in '{expr}'")
            return _BIN[type(node.op)](lhs, rhs)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            v = ev(node.operand)
            return _UNARY[type(node.op)](int(v) if isinstance(node.op, ast.Invert) else v)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            fname = node.func.id
            if fname == "byte":  # byte(n): 0-based index
                idx = int(ev(node.args[0]))
                if idx >= len(data):
                    raise IndexError
                return data[idx]
            if fname in _FUNCS:
                return _FUNCS[fname](*[ev(a) for a in node.args])
            raise FormulaError(f"Function '{fname}' not allowed")
        if isinstance(node, ast.Name):
            idx = letter_index(node.id)
            if idx is None:
                raise FormulaError(f"Unknown name '{node.id}'")
            if idx >= len(data):
                raise IndexError
            return data[idx]
        raise FormulaError(f"Unsupported syntax in '{expr}'")

    try:
        v = ev(tree)
    except (IndexError, ZeroDivisionError):
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return round(float(v), 4)


# --------------------------------------------------------------------------
# ISO-TP reassembly from ELM327 output (ATH1, spaces optional)
# --------------------------------------------------------------------------
HEX_RE = re.compile(r"^[0-9A-F]+$")


def parse_frames(lines: List[str], ext29: bool, want: Optional[str] = None) -> Dict[str, bytes]:
    """Return {response_header: payload_bytes} for every ECU that answered."""
    hlen = 8 if ext29 else 3
    frames: Dict[str, List[bytes]] = {}
    ath0_lines: List[str] = []
    for raw in lines:
        ln = raw.replace(" ", "").upper()
        if re.fullmatch(r"[0-9A-F]:[0-9A-F]+", ln) or re.fullmatch(r"[0-9A-F]{3}", ln):
            ath0_lines.append(ln)
            continue
        if not HEX_RE.fullmatch(ln) or len(ln) < hlen + 2 or (len(ln) - hlen) % 2:
            continue
        hdr, data = ln[:hlen], bytes.fromhex(ln[hlen:])
        if want and hdr != want.upper():
            continue
        frames.setdefault(hdr, []).append(data)

    out: Dict[str, bytes] = {}
    for hdr, fl in frames.items():
        buf = bytearray()
        total = None
        for d in fl:
            pci = d[0] >> 4
            if pci == 0:  # single frame
                n = d[0] & 0x0F
                if total is None:
                    out_payload = d[1:1 + n]
                    buf = bytearray(out_payload)
                    total = n
            elif pci == 1 and len(d) >= 2:  # first frame
                total = ((d[0] & 0x0F) << 8) | d[1]
                buf = bytearray(d[2:])
            elif pci == 2 and total is not None:  # consecutive
                buf.extend(d[1:])
        if total is not None:
            out[hdr] = bytes(buf[:total])

    if not out and ath0_lines:  # headers-off multi-frame fallback ("03E", "0: 62 01 01 ...")
        buf, total = bytearray(), None
        for ln in ath0_lines:
            if ":" in ln:
                buf.extend(bytes.fromhex(ln.split(":", 1)[1]))
            else:
                total = int(ln, 16)
        out["???"] = bytes(buf[:total] if total else buf)
    return out


# --------------------------------------------------------------------------
# Profiles
# --------------------------------------------------------------------------
def load_profiles() -> Dict[str, Dict[str, Any]]:
    profiles: Dict[str, Dict[str, Any]] = {}
    PROFILE_DIR.mkdir(exist_ok=True)
    for f in sorted(PROFILE_DIR.glob("*.json")):
        if f.name.startswith("_"):
            continue  # templates
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
            p.setdefault("id", f.stem)
            p["_file"] = f.name
            validate_profile(p)
            profiles[p["id"]] = p
        except Exception as e:
            log.error("EV profile %s ignored: %s", f.name, e)
            profiles[f.stem] = {"id": f.stem, "name": f"{f.name} (INVALID)", "error": str(e),
                                "_file": f.name, "requests": []}
    return profiles


def validate_profile(p: Dict[str, Any]) -> None:
    for k in ("name", "protocol", "requests"):
        if k not in p:
            raise ValueError(f"missing '{k}'")
    for r in p["requests"]:
        if r.get("type", "uds") not in ("uds", "monitor", "at"):
            raise ValueError(f"request {r.get('id')}: unknown type {r.get('type')}")
        for s in r.get("signals", []):
            if "formula" in s:
                ast.parse(s["formula"], mode="eval")
        if "cells" in r:
            ast.parse(r["cells"].get("formula", "A"), mode="eval")


def profile_summary(p: Dict[str, Any]) -> Dict[str, Any]:
    return {k: p.get(k) for k in ("id", "name", "make", "models", "confidence", "notes",
                                  "adapter_notes", "error", "_file")} | {
        "cells": (p.get("nominal") or {}).get("cells"),
        "capacity_kwh": (p.get("nominal") or {}).get("capacity_kwh"),
    }


def is_ext29(p: Dict[str, Any]) -> bool:
    return str(p.get("protocol")) in ("7", "9", "B")


# --------------------------------------------------------------------------
# ELM327 Wi-Fi TCP transport (real hardware)
# --------------------------------------------------------------------------
DEFAULT_WIFI_HOST = "192.168.0.10"
DEFAULT_WIFI_PORT = 35000
COMMON_WIFI_TARGETS: List[Tuple[str, int, str]] = [
    ("192.168.0.10", 35000, "ELM327 Wi-Fi Default"),
    ("192.168.4.1", 35000, "ELM327 Wi-Fi AP Alternate"),
]
_HOST_RE = re.compile(r"^[A-Za-z0-9._-]{1,253}$")


def parse_wifi_endpoint(target: Optional[str], port: Optional[int] = None) -> Tuple[str, int]:
    """Parse a Wi-Fi ELM327 endpoint ('192.168.0.10:35000', '192.168.0.10', etc.)."""
    raw = (target or "").strip()
    if raw.lower().startswith(("socket://", "tcp://")):
        raw = raw.split("://", 1)[1].strip()
    if not raw:
        raise ValueError("No Wi-Fi adapter IP/host specified")

    host = raw
    parsed_port = port
    if ":" in raw:
        h, p_str = raw.rsplit(":", 1)
        host = h.strip()
        if not p_str.strip().isdigit():
            raise ValueError(f"Invalid TCP port in '{target}'")
        parsed_port = int(p_str.strip())

    if not host or not _HOST_RE.fullmatch(host):
        raise ValueError(f"Invalid Wi-Fi host '{host}'")

    tcp_port = DEFAULT_WIFI_PORT if parsed_port is None else int(parsed_port)
    if not (1 <= tcp_port <= 65535):
        raise ValueError(f"TCP port out of range: {tcp_port}")
    return host, tcp_port


def probe_wifi_target(host: str, port: int = DEFAULT_WIFI_PORT, timeout: float = 0.4) -> bool:
    """Fast TCP reachability probe for a Wi-Fi ELM327 endpoint."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class WifiELMSocket:
    """Direct TCP socket wrapper for Wi-Fi ELM327 adapters (e.g. 192.168.0.10:35000)."""

    def __init__(self, host: str, port: int = DEFAULT_WIFI_PORT, timeout: float = 5.0,
                 read_timeout: float = 0.15) -> None:
        self.host = host
        self.port = int(port)
        self._read_timeout = read_timeout
        sock = socket.create_connection((self.host, self.port), timeout=timeout)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(read_timeout)
        self.sock: Optional[socket.socket] = sock
        self.is_open: bool = True

    @property
    def endpoint(self) -> str:
        return f"{self.host}:{self.port}"

    @property
    def in_waiting(self) -> int:
        if not self.is_open or self.sock is None:
            return 0
        try:
            r, _, _ = select.select([self.sock], [], [], 0)
            return 1 if r else 0
        except OSError:
            return 0

    def reset_input_buffer(self) -> None:
        if not self.is_open or self.sock is None:
            return
        for _ in range(16):
            try:
                r, _, _ = select.select([self.sock], [], [], 0)
                if not r:
                    break
                chunk = self.sock.recv(4096)
                if not chunk:
                    self.close()
                    break
            except OSError:
                break

    def write(self, data: bytes) -> int:
        if not self.is_open or self.sock is None:
            raise ConnectionError("Wi-Fi socket is closed")
        self.sock.sendall(data)
        return len(data)

    def flush(self) -> None:
        return None

    def read(self, size: int = 256) -> bytes:
        if not self.is_open or self.sock is None:
            return b""
        try:
            r, _, _ = select.select([self.sock], [], [], self._read_timeout)
            if not r:
                return b""
            chunk = self.sock.recv(max(size, 256))
            if not chunk:
                self.close()
                raise ConnectionError(f"Wi-Fi ELM327 ({self.endpoint}) closed the connection")
            return chunk
        except socket.timeout:
            return b""

    def close(self) -> None:
        self.is_open = False
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def open_wifi_socket(host: str, port: int = DEFAULT_WIFI_PORT, timeout: float = 5.0) -> WifiELMSocket:  # patched in tests
    return WifiELMSocket(host, port, timeout=timeout)


class ELMLink:
    def __init__(self, ser) -> None:
        self.ser = ser
        self.state: Dict[str, str] = {}

    def cmd(self, c: str, timeout: float = 3.0) -> List[str]:
        s = self.ser
        try:
            s.reset_input_buffer()
        except Exception:
            pass
        wire = b"\r" if c in ("", "\r") else (c + "\r").encode("ascii")
        s.write(wire)
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            chunk = s.read(s.in_waiting or 1)
            if chunk:
                buf.extend(chunk)
                if b">" in buf:
                    break
        text = buf.decode("ascii", "replace").replace(">", "")
        lines = [ln.strip() for ln in re.split(r"[\r\n]+", text) if ln.strip()]
        if c.strip() and lines and lines[0].replace(" ", "").upper() == c.replace(" ", "").upper():
            lines = lines[1:]  # echo
        return lines

    def set(self, key: str, at: str) -> List[str]:
        """Send an AT setting only if it changed (saves a round-trip per poll)."""
        if self.state.get(key) == at:
            return []
        self.state[key] = at
        return self.cmd(at, 1.5)

    def monitor(self, can_id: str, duration: float, max_lines: int = 4) -> List[str]:
        """Passive sniff of one CAN ID with ATMA + receive filter."""
        s = self.ser
        self.set("cra", f"ATCRA {can_id}")
        s.reset_input_buffer()
        s.write(b"ATMA\r")
        buf = bytearray()
        deadline = time.time() + duration
        while time.time() < deadline:
            chunk = s.read(s.in_waiting or 1)
            if chunk:
                buf.extend(chunk)
                if buf.count(b"\r") > max_lines + 1:
                    break
        s.write(b"\r")  # any char stops monitoring
        end = time.time() + 1.0
        while time.time() < end:
            chunk = s.read(s.in_waiting or 1)
            if chunk:
                buf.extend(chunk)
                if b">" in buf:
                    break
        text = buf.decode("ascii", "replace").replace(">", "")
        return [ln.strip() for ln in re.split(r"[\r\n]+", text)
                if ln.strip() and ln.strip().upper() not in ("ATMA", "STOPPED", "BUFFER FULL")]


ELM_ERRORS = ("NO DATA", "CAN ERROR", "BUFFER FULL", "UNABLE TO CONNECT", "BUS ERROR",
              "STOPPED", "?", "ERROR", "FB ERROR", "DATA ERROR", "BUS BUSY", "<RX ERROR")


def connect_wifi_elm(target: str, port: Optional[int] = None,
                     timeout: float = 5.0) -> Tuple[Any, str, str]:
    """Open a TCP socket to a Wi-Fi ELM327 adapter and verify its banner via ATI."""
    host, tcp_port = parse_wifi_endpoint(target, port)
    endpoint = f"{host}:{tcp_port}"
    sock = None
    try:
        sock = open_wifi_socket(host, tcp_port, timeout=timeout)
        sock.write(b"\r")  # wake / flush prompt (matches ELM327.py send_cmd("\r"))
        time.sleep(0.05)
        sock.reset_input_buffer()
        link = ELMLink(sock)
        resp = " ".join(link.cmd("ATI", 2.5))
        if "ELM" in resp.upper() or "STN" in resp.upper() or "OBD" in resp.upper():
            return sock, endpoint, resp
        sock.close()
        raise ConnectionError(f"No ELM327 banner from {endpoint} ({resp or 'silent'})")
    except Exception as e:
        try:
            if sock is not None:
                sock.close()
        except Exception:
            pass
        if isinstance(e, ConnectionError):
            raise
        raise ConnectionError(f"Could not connect to Wi-Fi ELM327 at {endpoint}: {e}") from e


# --------------------------------------------------------------------------
# EV session (real car)
# --------------------------------------------------------------------------
class EVSession:
    def __init__(self, link: ELMLink, profile: Dict[str, Any], banner: str = "") -> None:
        self.link = link
        self.p = profile
        self.ext29 = is_ext29(profile)
        self.banner = banner
        self.init_log: List[str] = []
        self.last_raw: Dict[str, str] = {}

    # ---- setup ----
    def initialise(self) -> List[str]:
        L = self.link
        base = ["ATD", "ATE0", "ATL0", "ATS0", "ATH1", "ATAT2", "ATCAF1", f"ATSP{self.p['protocol']}"]
        for c in base + list(self.p.get("init", [])):
            r = L.cmd(c, 2.0)
            self.init_log.append(f"{c} -> {' '.join(r) or '(none)'}")
        L.state.clear()
        return self.init_log

    def _addr(self, header: str, response: Optional[str], fc: Optional[str]) -> None:
        L = self.link
        h = header.upper()
        if self.ext29 and h == "7DF":
            h = "18DB33F1"  # functional broadcast on 29-bit CAN
        if self.ext29 and len(h) == 8:
            L.set("cp", f"ATCP {h[:2]}")
            L.set("sh", f"ATSH {h[2:]}")
        else:
            L.set("sh", f"ATSH {h}")
        L.set("cra", f"ATCRA {response.upper()}" if response else "ATAR")
        if fc:
            L.set("fcsh", f"ATFCSH {fc.upper()}")
            L.set("fcsd", "ATFCSD 300000")
            L.set("fcsm", "ATFCSM 1")
        else:
            L.set("fcsm", "ATFCSM 0")

    def request(self, header: str, response: Optional[str], data: str, fc: Optional[str] = None,
                timeout: float = 3.0) -> Tuple[Optional[bytes], Dict[str, bytes], str]:
        self._addr(header, response, fc)
        lines = self.link.cmd(data, timeout)
        raw = "\n".join(lines)
        joined = " ".join(lines).upper()
        if not lines or any(joined.strip().startswith(e) for e in ELM_ERRORS):
            return None, {}, raw or "NO RESPONSE"
        payloads = parse_frames(lines, self.ext29, response)
        if not payloads:
            return None, {}, raw
        first = next(iter(payloads.values()))
        return first, payloads, raw

    # ---- polling ----
    def run_request(self, r: Dict[str, Any]) -> Dict[str, Any]:
        typ = r.get("type", "uds")
        res: Dict[str, Any] = {"id": r.get("id"), "ok": False}
        try:
            if typ == "at":
                lines = self.link.cmd(r["request"], 2.0)
                txt = " ".join(lines)
                res["raw"] = txt
                m = re.search(r"(-?\d+(?:\.\d+)?)", txt)
                res["data"] = None
                res["number"] = float(m.group(1)) if m else None
                res["ok"] = m is not None
                return res
            if typ == "monitor":
                self._addr("7DF" if not self.ext29 else "18DB33F1", None, None)
                lines = self.link.monitor(r["can_id"], float(r.get("duration", 0.4)))
                hlen = 8 if self.ext29 else 3
                want = r["can_id"].upper()
                for ln in lines:
                    ln2 = ln.replace(" ", "").upper()
                    if HEX_RE.fullmatch(ln2) and ln2.startswith(want) and len(ln2) > hlen:
                        res["data"] = bytes.fromhex(ln2[hlen:] if len(ln2[hlen:]) % 2 == 0 else ln2[hlen:-1])
                        res["raw"] = ln
                        res["ok"] = True
                        break
                else:
                    res["raw"] = "\n".join(lines) or "no frames seen"
                self.link.set("cra", "ATAR")
                return res
            payload, _, raw = self.request(r["header"], r.get("response"), r["request"], r.get("fc_header"),
                                           float(r.get("timeout", 3.0)))
            res["raw"] = raw
            if payload is None:
                return res
            if payload[0] == 0x7F:
                res["error"] = f"Negative response NRC 0x{payload[2]:02X}" if len(payload) > 2 else "Negative response"
                return res
            res["data"] = payload[int(r.get("skip", 0)):]
            res["ok"] = True
        except Exception as e:
            res["error"] = str(e)
        return res


def decode_request(r: Dict[str, Any], res: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[List[float]]]:
    """Return ({key: {...signal}}, cell_values|None)."""
    out: Dict[str, Any] = {}
    data = res.get("data")
    for s in r.get("signals", []):
        val = None
        if r.get("type") == "at":
            val = res.get("number")
        elif data is not None and "formula" in s:
            try:
                val = eval_formula(s["formula"], data)
            except FormulaError as e:
                log.warning("%s: %s", s.get("key"), e)
        if val is not None:
            dec = s.get("decimals")
            if dec is not None:
                val = round(val, int(dec))
        key = s.get("key") or s.get("role")
        role = s.get("role")
        meta = ROLES.get(role, {})
        out[key] = {"label": s.get("label") or meta.get("label") or key, "value": val,
                    "unit": s.get("unit", meta.get("unit", "")), "role": role}
    cells = None
    c = r.get("cells")
    if c and data is not None:
        width = int(c.get("bytes", 1))
        off = int(c.get("offset", 0))
        cells = []
        for i in range(int(c["count"])):
            chunk = data[off + i * width: off + (i + 1) * width]
            if len(chunk) < width:
                break
            v = eval_formula(c.get("formula", "A"), chunk)
            if v is not None and (c.get("min_valid", 1.5) <= v <= c.get("max_valid", 5.0)):
                cells.append(round(v, 4))
            elif v is not None:
                cells.append(None)
    return out, cells


def derive(signals: Dict[str, Any], cells: Optional[List[float]], profile: Dict[str, Any]) -> Dict[str, Any]:
    """Build the standard role map (gauges) from decoded signals."""
    roles: Dict[str, Any] = {}
    for s in signals.values():
        if s.get("role") and s.get("value") is not None and s["role"] not in roles:
            roles[s["role"]] = s["value"]
    sign = float(profile.get("current_sign", 1))
    if "pack_current" in roles:
        roles["pack_current"] = round(roles["pack_current"] * sign, 2)
    if "power" not in roles and "pack_voltage" in roles and "pack_current" in roles:
        roles["power"] = round(roles["pack_voltage"] * roles["pack_current"] / 1000.0, 2)
    valid = [c for c in (cells or []) if c is not None]
    if valid:
        roles.setdefault("cell_v_max", max(valid))
        roles.setdefault("cell_v_min", min(valid))
    if "cell_v_max" in roles and "cell_v_min" in roles:
        roles["cell_delta"] = round((roles["cell_v_max"] - roles["cell_v_min"]) * 1000, 1)
    vmax = (profile.get("nominal") or {}).get("voltage_max")
    out = {}
    for k, v in roles.items():
        meta = dict(ROLES.get(k, {"label": k, "unit": "", "min": 0, "max": 100}))
        if k == "pack_voltage" and vmax:
            meta["max"] = vmax
        out[k] = {**meta, "value": v}
    return out


def cell_stats(cells: List[Optional[float]]) -> Dict[str, Any]:
    valid = [(i + 1, v) for i, v in enumerate(cells) if v is not None]
    if not valid:
        return {}
    vals = [v for _, v in valid]
    lo = min(valid, key=lambda x: x[1])
    hi = max(valid, key=lambda x: x[1])
    avg = sum(vals) / len(vals)
    sd = (sum((v - avg) ** 2 for v in vals) / len(vals)) ** 0.5
    outliers = [{"cell": i, "voltage": v, "deviation_mV": round((v - avg) * 1000, 1)}
                for i, v in valid if abs(v - avg) > max(0.02, 3 * sd)]
    return {"count": len(cells), "valid": len(valid), "min": lo[1], "min_cell": lo[0],
            "max": hi[1], "max_cell": hi[0], "avg": round(avg, 4),
            "delta_mV": round((hi[1] - lo[1]) * 1000, 1), "stdev_mV": round(sd * 1000, 2),
            "outliers": outliers, "values": cells}


# --------------------------------------------------------------------------
# EV simulator
# --------------------------------------------------------------------------
class EVSimulator:
    """A coherent fake EV: driving load, regen, SOC drift, one weak cell."""

    def __init__(self, profile: Dict[str, Any]) -> None:
        self.p = profile
        nom = profile.get("nominal") or {}
        self.ncells = int(nom.get("cells") or 96)
        self.capacity_ah = float(nom.get("capacity_ah") or 180)
        self.t0 = self.last = time.time()
        self.soc = 68.0
        self.weak = min(37, self.ncells) - 1
        self.cleared = False

    def _step(self) -> Tuple[float, List[float], float, float]:
        now = time.time()
        t = now - self.t0
        dt, self.last = now - self.last, now
        # city-driving style current: accel bursts + regen dips
        cur = 45 + 70 * math.sin(t / 4.0) + 25 * math.sin(t / 1.3) + random.uniform(-8, 8)
        if math.sin(t / 7.0) < -0.7:
            cur = -abs(cur) * 0.6  # regen braking
        self.soc = max(5.0, self.soc - cur * dt / 3600 / self.capacity_ah * 100 * 40)  # 40x time-lapse
        ocv = 3.50 + 0.0068 * self.soc
        cells = []
        for i in range(self.ncells):
            v = ocv - cur * 0.0009 + random.uniform(-0.003, 0.003)
            if i == self.weak:
                v -= 0.068 + cur * 0.0006  # weak cell: low and sags harder under load
            cells.append(round(v, 4))
        tmax = 31.0 + min(6, t / 120) + random.uniform(-0.2, 0.2)
        tmin = 24.0 + random.uniform(-0.2, 0.2)
        return cur, cells, tmax, tmin

    def live(self) -> Tuple[Dict[str, Any], Dict[str, Any], List[float]]:
        cur, cells, tmax, tmin = self._step()
        sign = float(self.p.get("current_sign", 1))
        signals = {
            "soc": {"role": "soc", "label": "SOC (BMS)", "value": round(self.soc, 1), "unit": "%"},
            "soc_display": {"role": "soc_display", "label": "SOC (Display)",
                            "value": round(max(0, (self.soc - 4) / 0.93), 1), "unit": "%"},
            "soh": {"role": "soh", "label": "State of Health", "value": 87.6, "unit": "%"},
            "pack_voltage": {"role": "pack_voltage", "label": "HV Pack Voltage",
                             "value": round(sum(cells), 1), "unit": "V"},
            "pack_current": {"role": "pack_current", "label": "HV Pack Current",
                             "value": round(cur * sign, 1), "unit": "A"},
            "batt_temp_max": {"role": "batt_temp_max", "label": "Battery Temp Max", "value": round(tmax, 1), "unit": "°C"},
            "batt_temp_min": {"role": "batt_temp_min", "label": "Battery Temp Min", "value": round(tmin, 1), "unit": "°C"},
            "aux_voltage": {"role": "aux_voltage", "label": "12V Aux Battery",
                            "value": round(14.15 + random.uniform(-0.05, 0.05), 2), "unit": "V"},
            "max_charge_kw": {"label": "Available Charge Power", "value": 77.0, "unit": "kW"},
            "max_discharge_kw": {"label": "Available Discharge Power", "value": 150.0, "unit": "kW"},
            "cum_charged_kwh": {"label": "Cumulative Energy Charged", "value": 18542.3, "unit": "kWh"},
            "cum_discharged_kwh": {"label": "Cumulative Energy Discharged", "value": 17611.8, "unit": "kWh"},
            "isolation_kohm": {"label": "HV Isolation Resistance", "value": 3125, "unit": "kΩ"},
            "fan_status": {"label": "Battery Fan / Coolant Pump", "value": 1, "unit": ""},
        }
        return signals, derive(signals, cells, self.p), cells

    def dtcs(self) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
        if self.cleared:
            return [], []
        stored = [{"code": "P0A7F", "description": dtc_description("P0A7F"), "module": "BMS",
                   "status": "confirmed"}]
        pending = [{"code": "P0AFA", "description": dtc_description("P0AFA"), "module": "BMS",
                    "status": "pending"}]
        return stored, pending


# --------------------------------------------------------------------------
# High-level EV controller used by OBDService
# --------------------------------------------------------------------------
class EVController:
    def __init__(self, profile: Dict[str, Any], session: Optional[EVSession] = None,
                 simulator: Optional[EVSimulator] = None) -> None:
        self.p = profile
        self.session = session
        self.sim = simulator
        self.last_cells: List[Optional[float]] = []

    def _requests(self, phase: str) -> List[Dict[str, Any]]:
        return [r for r in self.p.get("requests", []) if phase == "scan" or r.get("poll", "live") == "live"]

    def _poll(self, phase: str) -> Tuple[Dict[str, Any], Dict[str, Any], List[Optional[float]], Dict[str, Any]]:
        if self.sim:
            signals, roles, cells = self.sim.live()
            return signals, roles, cells, {"simulated": True}
        signals: Dict[str, Any] = {}
        cells: List[Optional[float]] = []
        raw: Dict[str, Any] = {}
        for r in self._requests(phase):
            res = self.session.run_request(r)
            raw[r.get("id")] = {"ok": res["ok"], "raw": res.get("raw"),
                                "hex": res["data"].hex(" ").upper() if res.get("data") else None,
                                **({"error": res["error"]} if res.get("error") else {})}
            sig, c = decode_request(r, res)
            signals.update(sig)
            if c is not None:
                cells.extend(c)
        if phase == "live" and not cells and self.last_cells:
            cells = []  # don't reuse stale cells for live gauges unless polled
        return signals, derive(signals, cells, self.p), cells, raw

    def live(self) -> Dict[str, Any]:
        signals, roles, _cells, _ = self._poll("live")
        pids = {k: roles[k] for k in GAUGE_ROLES if k in roles}
        for k in GAUGE_ROLES:  # always send the full gauge set
            pids.setdefault(k, {**ROLES[k], "value": None})
        extra = {k: v for k, v in signals.items() if not v.get("role") and v.get("value") is not None}
        return {"vehicle_type": "ev", "pids": pids, "extra": extra, "ts": time.time()}

    def full_scan(self) -> Dict[str, Any]:
        signals, roles, cells, raw = self._poll("scan")
        if cells:
            self.last_cells = cells
        stored, pending, dtc_errors = self.read_dtcs()
        return {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "source": "ev-simulator" if self.sim else "vehicle",
            "vehicle_type": "EV",
            "ev_profile": {"id": self.p.get("id"), "name": self.p.get("name"),
                           "confidence": self.p.get("confidence"),
                           "nominal": self.p.get("nominal")},
            "protocol": f"ATSP{self.p.get('protocol')}",
            "mil_on": bool(stored),
            "dtc_count": len(stored),
            "stored_dtcs": stored,
            "pending_dtcs": pending,
            "freeze_frame": {"dtc": None, "data": {}, "note": "Freeze frame not applicable / not read on EVs"},
            "battery": {k: {"label": v["label"], "value": v["value"], "unit": v["unit"]} for k, v in roles.items()},
            "cells": cell_stats(cells) if cells else {},
            "live_pids": {k: {"label": v["label"], "value": v["value"], "unit": v["unit"]}
                          for k, v in signals.items()},
            "extra_pids": {},
            "raw_responses": raw,
            "errors": dtc_errors,
        }

    def read_dtcs(self) -> Tuple[List[Dict[str, str]], List[Dict[str, str]], List[str]]:
        if self.sim:
            s, p = self.sim.dtcs()
            return s, p, []
        stored: List[Dict[str, str]] = []
        pending: List[Dict[str, str]] = []
        errors: List[str] = []
        sess = self.session
        seen = set()

        def add(lst, code, module, status):
            if (code, module) in seen:
                return
            seen.add((code, module))
            lst.append({"code": code, "description": dtc_description(code), "module": module, "status": status})

        # UDS 0x19 0x02 per module
        for m in self.p.get("dtc_modules", []):
            for req in ("1902FF", "190209"):
                try:
                    payload, _, raw = sess.request(m["header"], m.get("response"), req, m.get("fc_header"))
                except Exception as e:
                    errors.append(f"{m['name']}: {e}")
                    break
                if payload and payload[0] == 0x59:
                    recs = payload[3:]
                    for i in range(0, len(recs) - 3, 4):
                        b1, b2, ftb, st = recs[i:i + 4]
                        if b1 == 0 and b2 == 0:
                            continue
                        code = decode_dtc_bytes(b1, b2) + (f"-{ftb:02X}" if ftb else "")
                        if st & 0x08:
                            add(stored, code, m["name"], "confirmed")
                        elif st & 0x05:
                            add(pending, code, m["name"], "pending")
                    break
                if payload and payload[0] == 0x7F and req == "190209":
                    errors.append(f"{m['name']}: DTC read rejected (NRC)")
        # Generic OBD Mode 03 / 07 (functional broadcast)
        if not self.p.get("generic_dtc", True):
            pass
        else:
            hdr = "18DB33F1" if sess.ext29 else "7DF"
            for mode, lst, label in (("03", stored, "confirmed"), ("07", pending, "pending")):
                try:
                    _, payloads, _ = sess.request(hdr, None, mode)
                except Exception as e:
                    errors.append(f"Mode {mode}: {e}")
                    continue
                for h, pl in payloads.items():
                    if not pl or pl[0] != int(mode, 16) + 0x40:
                        continue
                    body = pl[2:] if len(pl) % 2 == 0 else pl[1:]
                    for i in range(0, len(body) - 1, 2):
                        if body[i] or body[i + 1]:
                            add(lst, decode_dtc_bytes(body[i], body[i + 1]), f"OBD {h}", label)
        return stored, pending, errors

    def clear(self) -> Dict[str, Any]:
        if self.sim:
            self.sim.cleared = True
            return {"ok": True, "message": "Simulated EV module codes cleared (UDS 0x14 / Mode 04)."}
        results = []
        for m in self.p.get("dtc_modules", []):
            try:
                payload, _, raw = self.session.request(m["header"], m.get("response"), "14FFFFFF", m.get("fc_header"))
                results.append(f"{m['name']}: {'OK' if payload and payload[0] == 0x54 else raw}")
            except Exception as e:
                results.append(f"{m['name']}: {e}")
        if self.p.get("generic_dtc", True):
            hdr = "18DB33F1" if self.session.ext29 else "7DF"
            try:
                _, payloads, raw = self.session.request(hdr, None, "04")
                results.append(f"Mode 04: {'OK' if payloads else raw}")
            except Exception as e:
                results.append(f"Mode 04: {e}")
        return {"ok": True, "message": ("Clear sent → " + "; ".join(results)) if results else "Nothing to clear"}

    def raw(self, cmd: str) -> str:
        if self.sim:
            return ""
        return "\n".join(self.session.link.cmd(cmd, 5.0))


def connect_ev(target: str, port: Optional[int], profile: Dict[str, Any]) -> Tuple[EVController, Dict[str, Any]]:
    """Open the Wi-Fi ELM327 adapter over TCP, initialise it for the profile and do a test poll."""
    sock, endpoint, banner = connect_wifi_elm(target, port)
    link = ELMLink(sock)
    sess = EVSession(link, profile, banner)
    sess.initialise()
    if str(profile.get("protocol")) == "0":  # auto: let the ELM search, then learn 11 vs 29-bit
        link.cmd("0100", 10.0)
        dpn = " ".join(link.cmd("ATDPN", 2.0)).upper().replace("A", "")
        sess.ext29 = dpn.strip() in ("7", "9", "B")
        link.state.clear()
    ctrl = EVController(profile, session=sess)
    info: Dict[str, Any] = {"endpoint": endpoint, "banner": banner, "init": sess.init_log}
    first = next((r for r in profile.get("requests", []) if r.get("type", "uds") != "at"), None)
    if first:
        res = sess.run_request(first)
        info["test_request"] = {"id": first.get("id"), "ok": res["ok"], "raw": res.get("raw")}
        if not res["ok"]:
            info["warning"] = (f"Adapter OK ({banner}) but the car did not answer '{first.get('request') or first.get('can_id')}'. "
                               "Make sure the car is ON/READY, the profile matches your vehicle, and (Tesla) "
                               "the adapter cable taps the right CAN bus.")
    return ctrl, info
