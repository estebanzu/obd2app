"""FastAPI integration tests covering hardware, ICE/EV simulators, profiles, raw console, and AI guardrails."""
from __future__ import annotations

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
    assert "ports" in r.json()
    assert r.json()["baud_options"] == ["auto", 38400, 115200]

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


def test_bad_port_does_not_crash(client):
    r = client.post("/api/connect", json={"port": "COM999", "baud": "38400"})
    assert r.status_code == 200
    assert r.json()["connected"] is False
    assert "error" in r.json()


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
