"""FastAPI integration tests covering hardware, ICE/EV simulators, profiles, raw console, and AI guardrails."""
from __future__ import annotations

import socket
import threading

import pytest
from fastapi.testclient import TestClient

import app as app_mod


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    """Keep tests from touching the user's sessions.json or .env."""
    monkeypatch.setattr(app_mod, "store", app_mod.Store(tmp_path / "sessions.json"))
    monkeypatch.setattr(app_mod, "ENV_PATH", tmp_path / ".env")
    app_mod.service.disconnect()
    app_mod.last_scan.clear()
    yield
    app_mod.service.disconnect()
    app_mod.last_scan.clear()


@pytest.fixture
def client():
    with TestClient(app_mod.app) as c:
        yield c


def test_root_and_ports_and_ev_profiles(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "OBD2" in r.text

    r = client.get("/api/ports")
    assert r.status_code == 200
    body = r.json()
    assert body["transport"] == "wifi"
    assert body["default_host"] == "192.168.0.10"
    assert body["default_port"] == 35000
    assert "ports" in body and body["ports"][0]["device"] == "192.168.0.10:35000"

    r = client.get("/api/ev/profiles")
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()]
    assert "hyundai_kia_64kwh" in ids
    assert "tesla_model3y" in ids
    assert "generic_ev" in ids


def test_ice_simulator_lifecycle(client):
    r = client.post("/api/connect", json={"simulator": True, "vehicle_type": "ice"})
    assert r.status_code == 200
    assert r.json()["mode"] == "simulator"
    assert r.json()["vehicle_type"] == "ice"

    r = client.get("/api/telemetry?once=true")
    assert r.status_code == 200
    pids = r.json()["pids"]
    assert set(pids.keys()) >= {"rpm", "coolant_temp", "stft_b1", "ltft_b1", "maf", "map", "throttle", "voltage"}

    r = client.post("/api/scan")
    assert r.status_code == 200
    s = r.json()
    assert {d["code"] for d in s["stored_dtcs"]} == {"P0171", "P0300"}
    assert s["pending_dtcs"][0]["code"] == "P0174"
    assert s["freeze_frame"]["dtc"]["code"] == "P0171"

    assert client.post("/api/raw", json={"command": "ATRV"}).json()["ok"] is True
    assert client.post("/api/raw", json={"command": "bad;cmd"}).json()["ok"] is False

    assert client.post("/api/clear").json()["ok"] is True
    assert client.post("/api/scan").json()["stored_dtcs"] == []
    assert client.post("/api/disconnect").json()["connected"] is False


def test_ev_simulator_lifecycle(client):
    r = client.post("/api/connect", json={"simulator": True, "vehicle_type": "ev", "ev_profile": "hyundai_kia_64kwh"})
    assert r.status_code == 200
    assert r.json()["vehicle_type"] == "ev"

    r = client.get("/api/telemetry?once=true")
    assert r.status_code == 200
    assert r.json()["vehicle_type"] == "ev"
    assert r.json()["pids"]["soc"]["value"] is not None

    r = client.post("/api/scan")
    assert r.status_code == 200
    s = r.json()
    assert s["vehicle_type"] == "EV"
    assert s["stored_dtcs"][0]["code"] == "P0A7F"
    assert s["cells"]["count"] == 98
    assert s["cells"]["min_cell"] == 37

    assert client.post("/api/clear").json()["ok"] is True
    assert client.post("/api/scan").json()["stored_dtcs"] == []


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeWifiELMServer:
    """In-process TCP ELM327 v1.5 Wi-Fi adapter mimicking the real hardware over 127.0.0.1."""

    def __init__(self, car_on: bool = True):
        self.car_on = car_on
        self.cleared = False
        self.seen_cmds: list[str] = []
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.srv.settimeout(0.2)
        self.port = self.srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(0.2)
        buf = b""
        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(1024)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk
                while b"\r" in buf:
                    raw_cmd, buf = buf.split(b"\r", 1)
                    cmd = raw_cmd.decode("ascii", errors="ignore").strip().upper().replace(" ", "")
                    resp = self._respond(cmd)
                    conn.sendall((resp + "\r\r>").encode("ascii"))
        except OSError:
            pass
        finally:
            conn.close()

    def _respond(self, c: str) -> str:
        if not c:
            return "?"
        self.seen_cmds.append(c)
        if c == "ATI":
            return "ELM327 v1.5"
        if c == "ATRV":
            return "12.4V"
        if c == "ATDP":
            return "AUTO, ISO 15765-4 (CAN 11/500)" if self.car_on else "AUTO"
        if c == "ATDPN":
            return "A6" if self.car_on else "A0"
        if c.startswith("AT"):
            return "OK"
        if not self.car_on:
            return "NO DATA"
        table = {
            # Supports PIDs 01, 04, 05, 06, 07, 0B, 0C, 0D, 0F, 10, 11 (not 42 -> exercises ATRV fallback!)
            "0100": "SEARCHING...\r41 00 98 3B A0 11\r41 00 98 3B A0 11",
            "0101": "41 01 82 07 65 00",  # MIL ON, 2 DTCs
            "0105": "41 05 82",           # 90 C
            "0106": "41 06 8C",           # +9.38% STFT
            "0107": "41 07 90",           # +12.5% LTFT
            "010B": "41 0B 21",           # 33 kPa MAP
            "010C": "41 0C 0B B8",        # 750 rpm
            "010D": "41 0D 00",           # 0 km/h
            "0110": "41 10 01 0E",        # 2.70 g/s MAF
            "0111": "41 11 26",           # 14.9% throttle
            "03": "43 02 01 71 03 00" if not self.cleared else "43 00",
            "07": "47 01 01 74" if not self.cleared else "47 00",
            "0A": "4A 00",
            "020200": "42 02 00 01 71" if not self.cleared else "NO DATA",
            "020C00": "42 0C 00 1F 40",   # 2000 rpm freeze frame
            "04": "44",
        }
        if c == "04":
            self.cleared = True
        return table.get(c, "NO DATA")

    def close(self) -> None:
        self._stop.set()
        try:
            self.srv.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def test_bad_wifi_target_does_not_crash(client):
    unused_port = _free_tcp_port()
    r = client.post("/api/connect", json={"host": "127.0.0.1", "tcp_port": unused_port})
    assert r.status_code == 200
    assert r.json()["connected"] is False
    assert "error" in r.json()

    r2 = client.post("/api/connect", json={"port": "bad host;inject"})
    assert r2.status_code == 200
    assert r2.json()["connected"] is False
    assert "error" in r2.json()


def test_wifi_tcp_ice_full_lifecycle(client):
    srv = FakeWifiELMServer(car_on=True)
    try:
        r = client.post("/api/connect", json={"host": "127.0.0.1", "tcp_port": srv.port, "vehicle_type": "ice"})
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "obd"
        assert body["car_connected"] is True
        assert body["transport"] == "wifi"
        assert body["port"] == f"127.0.0.1:{srv.port}"
        assert "ATSP0" in srv.seen_cmds and "ATD" in srv.seen_cmds and "ATAT2" in srv.seen_cmds
        assert "ATZ" not in srv.seen_cmds  # matches ELM327.py (avoids Wi-Fi reset hang)

        live = client.get("/api/telemetry?once=true").json()["pids"]
        assert live["rpm"]["value"] == 750.0
        assert live["coolant_temp"]["value"] == 90.0
        assert live["maf"]["value"] == 2.7
        assert live["voltage"]["value"] == 12.4  # ATRV fallback when 0142 unsupported

        scan = client.post("/api/scan").json()
        assert scan["mil_on"] is True
        assert {d["code"] for d in scan["stored_dtcs"]} == {"P0171", "P0300"}
        assert scan["pending_dtcs"][0]["code"] == "P0174"
        assert scan["freeze_frame"]["dtc"]["code"] == "P0171"
        assert scan["freeze_frame"]["data"]["DTC_RPM"]["value"] == 2000.0

        raw = client.post("/api/raw", json={"command": "ATRV"}).json()
        assert raw["ok"] is True and "12.4V" in raw["response"]

        assert client.post("/api/clear").json()["ok"] is True
        assert client.post("/api/scan").json()["stored_dtcs"] == []
        assert client.post("/api/disconnect").json()["connected"] is False
    finally:
        srv.close()


def test_wifi_tcp_ignition_off_raw_fallback(client):
    srv = FakeWifiELMServer(car_on=False)
    try:
        r = client.post("/api/connect", json={"port": f"127.0.0.1:{srv.port}"})
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "raw"
        assert body["connected"] is True
        assert body["car_connected"] is False
        assert "warning" in body

        raw = client.post("/api/raw", json={"command": "ATRV"}).json()
        assert raw["ok"] is True and "12.4V" in raw["response"]
        assert client.post("/api/disconnect").json()["connected"] is False
    finally:
        srv.close()


def test_profiles_crud_and_ai_without_key(client, monkeypatch):
    r = client.post("/api/profiles", json={"vehicle": {"year": "2021", "make": "Hyundai", "model": "Kona EV"}})
    assert r.status_code == 200
    pid = r.json()["id"]
    assert any(p["id"] == pid for p in client.get("/api/profiles").json())
    assert client.delete(f"/api/profiles/{pid}").json()["ok"] is True

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    app_mod.ai.reset()
    r = client.post("/api/diagnose", json={"vehicle": {"make": "Ford"}, "symptoms": "rough idle"})
    assert r.status_code == 502
    assert "GEMINI_API_KEY" in r.json()["detail"]


def test_security_hardening_and_ev_autoscan(client, tmp_path, monkeypatch):
    # 1. CSV upload must not read arbitrary local files by path
    secret_file = tmp_path / "secret.csv"
    secret_file.write_text("RPM,Coolant\n900,88\n", encoding="utf-8")
    r = client.post("/api/testdata/upload", json={"csv_text": str(secret_file)})
    assert r.status_code == 400

    # 2. Settings model validation rejects newline injection
    r = client.post("/api/settings", json={"model": "gemini-2.5-flash\nINJECTED=1"})
    assert r.status_code == 400
    r = client.post("/api/settings", json={"model": "gemini-2.5-flash"})
    assert r.status_code == 200
    assert r.json()["model"] == "gemini-2.5-flash"

    # 3. Diagnose auto-scans when connected in real "ev" mode
    called = {"scan": 0}
    fake_snap = {"vehicle_type": "EV", "stored_dtcs": [{"code": "P0A7F", "description": "Pack"}], "live_pids": {}}
    monkeypatch.setattr(app_mod.service, "mode", "ev")
    monkeypatch.setattr(app_mod.service, "full_scan", lambda: (called.__setitem__("scan", called["scan"] + 1) or fake_snap))
    monkeypatch.setattr(app_mod.ai, "diagnose", lambda *a, **kw: "## 1. Summary\nEV test ok.")
    r = client.post("/api/diagnose", json={"vehicle": {"make": "Hyundai"}, "use_enrichment": False})
    assert r.status_code == 200
    assert called["scan"] == 1
    assert r.json()["snapshot"]["vehicle_type"] == "EV"


def test_pwa_assets_and_headers(client):
    r = client.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert "application/manifest+json" in r.headers["content-type"]
    manifest = r.json()
    assert manifest["start_url"] == "/"
    assert manifest["display"] == "standalone"
    assert len(manifest["icons"]) >= 3

    r = client.get("/sw.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert r.headers.get("service-worker-allowed") == "/"
    assert "no-cache" in r.headers.get("cache-control", "")
    assert "/api/" in r.text

    for icon in ("/static/icons/icon.svg", "/static/icons/icon-192.png", "/static/icons/icon-512.png",
                 "/static/icons/icon-maskable-512.png", "/static/icons/apple-touch-icon.png"):
        ir = client.get(icon)
        assert ir.status_code == 200 and len(ir.content) > 100
