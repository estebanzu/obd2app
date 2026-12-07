"""
OBD2 hardware / simulator service.

Wraps python-OBD (ELM327) with:
  * Windows COM port discovery (serial.tools.list_ports)
  * Graceful handling of slow ELM327 v2.1 clones (fast=False, long timeouts,
    every call wrapped so a flaky adapter never crashes the server)
  * Raw AT / hex console over the same pyserial handle
  * A realistic Demo / Simulator mode (lean condition + random misfire)
"""
from __future__ import annotations

import logging
import math
import random
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import serial
import serial.tools.list_ports

import ev_service
import replay_service

try:
    import obd  # python-OBD
    from obd import OBDStatus

    obd.logger.setLevel(logging.WARNING)
except Exception:  # pragma: no cover - library missing
    obd = None
    OBDStatus = None

log = logging.getLogger("obd_service")

# --------------------------------------------------------------------------
# PID definitions
# --------------------------------------------------------------------------
# key -> (python-OBD command name, label, unit, gauge min, gauge max)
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

# Mode 02 freeze-frame PIDs
FREEZE_PIDS = [
    "DTC_RPM", "DTC_SPEED", "DTC_COOLANT_TEMP", "DTC_ENGINE_LOAD",
    "DTC_SHORT_FUEL_TRIM_1", "DTC_LONG_FUEL_TRIM_1", "DTC_MAF",
    "DTC_INTAKE_PRESSURE", "DTC_THROTTLE_POS", "DTC_INTAKE_TEMP", "DTC_FUEL_STATUS",
]

BAUD_OPTIONS = ["auto", 38400, 115200]


def _fmt_value(value: Any) -> Dict[str, Any]:
    """Convert a python-OBD response value (pint Quantity, tuple, object) to JSON."""
    if value is None:
        return {"value": None, "unit": ""}
    if hasattr(value, "magnitude"):
        mag = value.magnitude
        try:
            mag = round(float(mag), 2)
        except Exception:
            pass
        unit = str(value.units)
        unit = {
            "revolutions_per_minute": "rpm", "degree_Celsius": "°C", "percent": "%",
            "gps": "g/s", "kilopascal": "kPa", "volt": "V", "kph": "km/h",
            "degree": "°", "second": "s", "kilometer": "km",
        }.get(unit, unit)
        return {"value": mag, "unit": unit}
    if isinstance(value, (list, tuple)):
        return {"value": ", ".join(str(v) for v in value if v), "unit": ""}
    return {"value": str(value), "unit": ""}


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
        # occasional misfire stumble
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
            "ATZ": "ELM327 v2.1", "ATI": "ELM327 v2.1", "AT@1": "OBDII to RS232 Interpreter",
            "ATRV": f"{14.1 + random.uniform(-0.1, 0.1):.1f}V",
            "ATDP": "AUTO, ISO 15765-4 (CAN 11/500)", "ATDPN": "A6",
            "0100": "7E8 06 41 00 BE 3F A8 13",
            "010C": "7E8 04 41 0C 0B A4", "0105": "7E8 03 41 05 82",
            "0902": "7E8 10 14 49 02 01 31 46 54\n7E8 21 46 57 31 45 54 34 45\n7E8 22 46 41 31 32 33 34 35",
            "03": "" if self.cleared else "7E8 06 43 02 01 71 03 00",
            "07": "" if self.cleared else "7E8 04 47 01 01 74",
            "04": "7E8 01 44",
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
        self.mode = "disconnected"  # disconnected | simulator | obd | raw
        self.connection = None       # obd.OBD
        self.raw_serial: Optional[serial.Serial] = None
        self.sim: Optional[Simulator] = None
        self.port: Optional[str] = None
        self.baud: Any = None
        self.protocol: Optional[str] = None
        self.message: str = "Not connected"
        self.supported: set = set()
        self.ev: Optional[ev_service.EVController] = None
        self.replay: Optional[replay_service.ReplayController] = None

    # ---------------- ports ----------------
    @staticmethod
    def list_ports() -> List[Dict[str, str]]:
        ports = []
        try:
            for p in serial.tools.list_ports.comports():
                ports.append({
                    "device": p.device,
                    "description": p.description or "",
                    "hwid": p.hwid or "",
                    "manufacturer": getattr(p, "manufacturer", "") or "",
                })
        except Exception as e:  # pragma: no cover
            log.warning("Port scan failed: %s", e)

        def sort_key(p):
            m = re.search(r"(\d+)$", p["device"])
            return (0 if p["device"].upper().startswith("COM") else 1,
                    int(m.group(1)) if m else 0, p["device"])

        return sorted(ports, key=sort_key)

    # ---------------- status ----------------
    def status(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "connected": self.mode != "disconnected",
            "port": self.port,
            "baud": self.baud,
            "protocol": self.protocol,
            "message": self.message,
            "car_connected": self.mode in ("simulator", "obd", "ev", "test_data"),
            "vehicle_type": "ev" if self.ev else "ice",
            "ev_profile": ({"id": self.ev.p.get("id"), "name": self.ev.p.get("name"),
                            "confidence": self.ev.p.get("confidence")} if self.ev else None),
            "test_data": self.replay.info() if self.replay else None,
        }

    # ---------------- connect / disconnect ----------------
    def connect(self, port: Optional[str], baud: Any = "auto", simulator: bool = False,
                vehicle_type: str = "ice", ev_profile: Optional[str] = None,
                test_data: bool = False, scenario: Optional[str] = None,
                dataset: Optional[str] = None, csv_text: Optional[str] = None,
                csv_name: Optional[str] = None) -> Dict[str, Any]:
        with self.lock:
            self.disconnect()
            if test_data or scenario or dataset or csv_text is not None:
                return self._connect_test_data(scenario, dataset, csv_text, csv_name)
            if vehicle_type == "ev":
                return self._connect_ev(port, baud, simulator, ev_profile)
            if simulator:
                self.sim = Simulator()
                self.mode = "simulator"
                self.port = "SIMULATOR"
                self.baud = "n/a"
                self.protocol = "ISO 15765-4 (CAN 11/500) [simulated]"
                self.message = "Demo / Simulator mode active"
                return self.status()

            if not port:
                self.message = "No COM port selected"
                return {**self.status(), "error": self.message}
            if obd is None:
                self.message = "python-OBD library not installed"
                return {**self.status(), "error": self.message}

            baudrate = None if str(baud).lower() in ("auto", "", "none") else int(baud)
            self.port, self.baud = port, baud
            conn = None
            try:
                # fast=False + generous timeout: required for slow ELM327 v2.1 clones
                conn = obd.OBD(port, baudrate=baudrate, fast=False, timeout=5,
                               check_voltage=True)
                st = conn.status()
            except Exception as e:
                log.exception("OBD connect error")
                st = None
                self.message = f"Connection error: {e}"

            if conn is not None and st in (OBDStatus.CAR_CONNECTED, OBDStatus.OBD_CONNECTED):
                self.connection = conn
                self.mode = "obd"
                try:
                    self.protocol = conn.protocol_name()
                except Exception:
                    self.protocol = "unknown"
                try:
                    self.supported = {c.name for c in conn.supported_commands}
                except Exception:
                    self.supported = set()
                self.message = f"Connected to vehicle via {port} ({self.protocol})"
                return self.status()

            if conn is not None and st == OBDStatus.ELM_CONNECTED:
                # Adapter is alive but no OBD protocol found (ignition off, EV, etc.)
                # Keep the port open so the raw console still works.
                self.connection = conn
                self.mode = "raw"
                self.protocol = None
                self.message = ("ELM327 adapter found but vehicle ECU did not respond. "
                                "Raw console available (turn ignition ON and reconnect for OBD).")
                return {**self.status(), "warning": self.message}

            # Total failure via python-OBD -> try plain pyserial so raw console works
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            try:
                self.raw_serial = serial.Serial(port, baudrate or 38400, timeout=1)
                self.mode = "raw"
                self.message = (f"python-OBD could not initialise the adapter on {port}. "
                                "Port opened in raw-serial mode for the AT console.")
                return {**self.status(), "warning": self.message}
            except Exception as e:
                self.mode = "disconnected"
                self.message = f"Could not open {port}: {e}"
                return {**self.status(), "error": self.message}

    def _connect_ev(self, port: Optional[str], baud: Any, simulator: bool,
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
            self.port, self.baud = "SIMULATOR", "n/a"
            self.protocol = f"EV simulator · {prof['name']}"
            self.message = f"EV Simulator active ({prof['name']})"
            return self.status()
        if not port:
            self.message = "No COM port selected"
            return {**self.status(), "error": self.message}
        try:
            ctrl, info = ev_service.connect_ev(port, baud, prof)
        except Exception as e:
            log.warning("EV connect failed: %s", e)
            self.message = f"EV connect failed: {e}"
            return {**self.status(), "error": self.message}
        self.ev = ctrl
        self.raw_serial = ctrl.session.link.ser
        self.mode = "ev"
        self.port, self.baud = port, info.get("baud")
        self.protocol = f"ATSP{prof['protocol']} · {prof['name']}"
        self.message = f"EV mode on {port} @ {info.get('baud')} ({info.get('banner')})"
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
        self.baud = "n/a"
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
                if self.connection is not None:
                    self.connection.close()
            except Exception:
                pass
            try:
                if self.raw_serial is not None:
                    self.raw_serial.close()
            except Exception:
                pass
            self.connection = None
            self.raw_serial = None
            self.sim = None
            self.mode = "disconnected"
            self.port = self.baud = self.protocol = None
            self.supported = set()
            self.message = "Not connected"
            return self.status()

    # ---------------- queries ----------------
    def _query(self, name: str, force: bool = False) -> Dict[str, Any]:
        if self.connection is None or not obd.commands.has_name(name):
            return {"value": None, "unit": ""}
        cmd = obd.commands[name]
        try:
            if not force and not self.connection.supports(cmd):
                return {"value": None, "unit": "", "unsupported": True}
            r = self.connection.query(cmd, force=force)
            if r is None or r.is_null():
                return {"value": None, "unit": ""}
            return _fmt_value(r.value)
        except Exception as e:
            log.warning("Query %s failed: %s", name, e)
            return {"value": None, "unit": "", "error": str(e)}

    def _require_car(self) -> Optional[str]:
        if self.mode not in ("simulator", "obd", "ev", "test_data"):
            return "Not connected to a vehicle (connect to an adapter or enable Simulator/Test Data mode)."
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
            pids = {}
            for k, (name, label, unit, lo, hi) in LIVE_PIDS.items():
                v = self._query(name)
                pids[k] = {"label": label, "value": v["value"],
                           "unit": v.get("unit") or unit, "min": lo, "max": hi}
            return {"vehicle_type": "ice", "pids": pids, "ts": time.time()}

    @staticmethod
    def _fmt_dtcs(raw) -> List[Dict[str, str]]:
        out = []
        for item in raw or []:
            try:
                code, desc = item
            except Exception:
                code, desc = str(item), ""
            out.append({"code": code, "description": desc or "Unknown / manufacturer specific"})
        return out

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

            result: Dict[str, Any] = {"timestamp": ts, "source": "vehicle", "vehicle_type": "ICE",
                                      "protocol": self.protocol, "errors": []}
            # Monitor status / MIL
            try:
                r = self.connection.query(obd.commands.STATUS)
                if not r.is_null():
                    result["mil_on"] = bool(r.value.MIL)
                    result["dtc_count"] = int(r.value.DTC_count)
            except Exception as e:
                result["errors"].append(f"STATUS: {e}")
            # Mode 03 stored
            try:
                r = self.connection.query(obd.commands.GET_DTC, force=True)
                result["stored_dtcs"] = self._fmt_dtcs(None if r.is_null() else r.value)
            except Exception as e:
                result["stored_dtcs"] = []
                result["errors"].append(f"Mode 03: {e}")
            # Mode 07 pending
            try:
                r = self.connection.query(obd.commands.GET_CURRENT_DTC, force=True)
                result["pending_dtcs"] = self._fmt_dtcs(None if r.is_null() else r.value)
            except Exception as e:
                result["pending_dtcs"] = []
                result["errors"].append(f"Mode 07: {e}")
            # Mode 0A permanent DTCs (emissions-related, survive Mode 04 clear)
            result["permanent_dtcs"] = []
            try:
                cmd_0a = obd.OBDCommand("GET_PERM_DTC", "Permanent DTCs", b"0A", 0, obd.decoders.dtc, obd.ECU.ALL, False)
                r = self.connection.query(cmd_0a, force=True)
                result["permanent_dtcs"] = self._fmt_dtcs(None if r.is_null() else r.value)
            except Exception as e:
                result["errors"].append(f"Mode 0A: {e}")
            # Mode 02 freeze frame
            ff: Dict[str, Any] = {"dtc": None, "data": {}}
            try:
                # True Mode 02 PID 02 ("0202") = DTC that stored the freeze frame
                r = self.connection.query(obd.commands["DTC_FREEZE_DTC"], force=True)
                if r.is_null():
                    r = self.connection.query(obd.commands.FREEZE_DTC, force=True)
                if not r.is_null() and r.value:
                    code, desc = r.value if isinstance(r.value, tuple) else (str(r.value), "")
                    if code and code != "P0000":
                        ff["dtc"] = {"code": code, "description": desc}
            except Exception as e:
                result["errors"].append(f"Mode 02: {e}")
            if ff["dtc"]:
                for name in FREEZE_PIDS:
                    v = self._query(name, force=True)
                    if v.get("value") is not None:
                        ff["data"][name] = v
            result["freeze_frame"] = ff
            # Live snapshot
            live = {}
            for k, (name, label, unit, _, _) in LIVE_PIDS.items():
                v = self._query(name)
                live[k] = {"label": label, "value": v["value"], "unit": v.get("unit") or unit}
            result["live_pids"] = live
            extra = {}
            for name in SNAPSHOT_EXTRA:
                v = self._query(name)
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
            try:
                r = self.connection.query(obd.commands.CLEAR_DTC, force=True)
                raw = [m.raw() for m in r.messages] if r and r.messages else []
                return {"ok": True, "message": "CLEAR_DTC (Mode 04) sent.", "raw": raw}
            except Exception as e:
                return {"ok": False, "error": f"Clear failed: {e}"}

    # ---------------- raw console ----------------
    def _serial_handle(self) -> Optional[serial.Serial]:
        if self.raw_serial is not None:
            return self.raw_serial
        if self.connection is not None:
            iface = getattr(self.connection, "interface", None)
            port = getattr(iface, "_ELM327__port", None)
            if port is not None:
                return port
        return None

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
            ser = self._serial_handle()
            if ser is None or not getattr(ser, "is_open", False):
                return {"ok": False, "error": "No open serial port. Connect to an adapter first."}
            try:
                ser.reset_input_buffer()
                ser.write((cmd + "\r").encode("ascii"))
                ser.flush()
                buf = bytearray()
                deadline = time.time() + timeout
                while time.time() < deadline:
                    chunk = ser.read(ser.in_waiting or 1)
                    if chunk:
                        buf.extend(chunk)
                        if b">" in buf:
                            break
                text = buf.decode("ascii", errors="replace")
                text = text.replace(">", "").replace("\r\n", "\n").replace("\r", "\n")
                lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
                # strip echo if present
                if lines and lines[0].replace(" ", "").upper() == cmd.replace(" ", "").upper():
                    lines = lines[1:]
                resp = "\n".join(lines) if lines else ("(timeout - no prompt)" if b">" not in buf else "")
                if self.ev and self.ev.session:
                    self.ev.session.link.state.clear()  # user may have changed headers; resend before next poll
                return {"ok": True, "command": cmd, "response": resp}
            except Exception as e:
                return {"ok": False, "error": f"Serial error: {e}"}


service = OBDService()
