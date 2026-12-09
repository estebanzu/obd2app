"""
AI-powered OBD2 Diagnostic Desktop Web App - FastAPI entry point.

Run:  python app.py      (or start.bat on Windows)
Open: http://127.0.0.1:8000
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from dotenv import load_dotenv, set_key
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
SESSIONS_PATH = BASE_DIR / "sessions.json"
STATIC_DIR = BASE_DIR / "static"

load_dotenv(ENV_PATH)

import data_fetcher  # noqa: E402
import ev_service  # noqa: E402
import replay_service  # noqa: E402
from ai_service import ai  # noqa: E402  (needs env loaded first)
from obd_service import DEFAULT_WIFI_HOST, DEFAULT_WIFI_PORT, TRANSPORT_TYPE, OBDService, service  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    yield
    service.disconnect()  # close the Wi-Fi ELM327 TCP socket on shutdown


app = FastAPI(title="AI OBD2 Diagnostic", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --------------------------------------------------------------------------
# sessions.json storage
# --------------------------------------------------------------------------
class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()

    def load(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"profiles": [], "sessions": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            data.setdefault("profiles", [])
            data.setdefault("sessions", [])
            return data
        except Exception:
            log.exception("sessions.json unreadable; backing up and starting fresh")
            try:
                self.path.replace(self.path.with_suffix(".corrupt.json"))
            except Exception:
                pass
            return {"profiles": [], "sessions": []}

    def save(self, data: Dict[str, Any]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self.path)


store = Store(SESSIONS_PATH)
last_scan: Dict[str, Any] = {}
last_scan_lock = threading.Lock()
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,100}$")


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------
class ConnectReq(BaseModel):
    host: Optional[str] = None         # Wi-Fi ELM327 IP/hostname (default 192.168.0.10)
    tcp_port: Optional[int] = None     # Wi-Fi ELM327 TCP port (default 35000)
    port: Optional[str] = None         # Optional "host:port" shorthand
    simulator: bool = False
    vehicle_type: str = "ice"          # "ice" (gas/diesel/hybrid OBD-II) or "ev"
    ev_profile: Optional[str] = None   # id of a JSON profile in ev_profiles/
    test_data: bool = False            # Test Data / CSV replay mode
    scenario: Optional[str] = None     # test_data/scenarios/<id>.json
    dataset: Optional[str] = None      # filename in test_data/external/
    csv_text: Optional[str] = None     # uploaded CSV contents
    csv_name: Optional[str] = None


class RawReq(BaseModel):
    command: str = Field(..., max_length=64)


class Vehicle(BaseModel):
    year: str = ""
    make: str = ""
    model: str = ""
    engine: str = ""
    vin: str = ""
    mileage: str = ""


class DiagnoseReq(BaseModel):
    vehicle: Vehicle = Vehicle()
    symptoms: str = ""
    snapshot: Optional[Dict[str, Any]] = None
    enrichment: Optional[Dict[str, Any]] = None
    use_enrichment: bool = True


class TestDataLoadReq(BaseModel):
    scenario: Optional[str] = None
    dataset: Optional[str] = None
    csv_text: Optional[str] = None
    csv_filename: str = "uploaded.csv"


class ReplayControlReq(BaseModel):
    action: str = "step"
    index: Optional[int] = None


class ChatReq(BaseModel):
    session_id: str
    message: str = Field(..., min_length=1, max_length=4000)


class ProfileReq(BaseModel):
    id: Optional[str] = None
    name: Optional[str] = None
    vehicle: Vehicle


class SettingsReq(BaseModel):
    api_key: str = ""
    model: Optional[str] = None


# --------------------------------------------------------------------------
# Frontend & PWA
# --------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest():
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/sw.js", include_in_schema=False)
def pwa_service_worker():
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


# --------------------------------------------------------------------------
# Hardware
# --------------------------------------------------------------------------
@app.get("/api/ports")
def api_ports(probe: bool = False):
    return {
        "transport": TRANSPORT_TYPE,
        "default_host": DEFAULT_WIFI_HOST,
        "default_port": DEFAULT_WIFI_PORT,
        "ports": OBDService.list_ports(probe=probe),
    }


@app.get("/api/status")
def api_status():
    return service.status()


@app.post("/api/connect")
def api_connect(req: ConnectReq):
    try:
        return service.connect(
            port=req.port,
            simulator=req.simulator,
            vehicle_type=req.vehicle_type,
            ev_profile=req.ev_profile,
            test_data=req.test_data,
            scenario=req.scenario,
            dataset=req.dataset,
            csv_text=req.csv_text,
            csv_name=req.csv_name,
            host=req.host,
            tcp_port=req.tcp_port,
        )
    except Exception as e:  # never crash the server on flaky adapters
        log.exception("connect failed")
        service.disconnect()
        return JSONResponse({**service.status(), "error": f"Connect failed: {e}"}, status_code=200)


@app.get("/api/ev/profiles")
def api_ev_profiles():
    """EV decoding profiles found in ev_profiles/*.json (re-read on every call, so new files appear instantly)."""
    profs = ev_service.load_profiles()
    order = ["hyundai_kia_64kwh", "hyundai_kia_egmp", "nissan_leaf", "chevy_bolt", "tesla_model3y", "vw_meb", "generic_ev"]
    items = sorted(profs.values(), key=lambda p: (order.index(p["id"]) if p["id"] in order else 99, p.get("name", "")))
    return [ev_service.profile_summary(p) for p in items]


@app.post("/api/disconnect")
def api_disconnect():
    with last_scan_lock:
        last_scan.clear()
    return service.disconnect()


# --------------------------------------------------------------------------
# Test Data / CSV replay
# --------------------------------------------------------------------------
@app.get("/api/testdata/scenarios")
def api_testdata_scenarios():
    scenarios = replay_service.list_scenarios()
    return {"scenarios": scenarios, "count": len(scenarios)}


@app.get("/api/testdata/datasets")
def api_testdata_datasets():
    items = data_fetcher.list_external_datasets()
    return {
        "datasets": items,
        "count": len(items),
        "directory": str(data_fetcher.EXTERNAL_DIR.relative_to(BASE_DIR))
        if data_fetcher.EXTERNAL_DIR.is_relative_to(BASE_DIR) else str(data_fetcher.EXTERNAL_DIR),
        "hint": "Run 'python data_fetcher.py' to populate public GitHub OBD-II logs.",
    }


@app.get("/api/testdata/state")
def api_testdata_state():
    return {"status": service.status(), "test_data": service.replay_info()}


@app.post("/api/testdata/load")
def api_testdata_load(req: TestDataLoadReq):
    if not any([req.scenario, req.dataset, req.csv_text]):
        raise HTTPException(400, "Choose a scenario, a fetched dataset, or upload CSV text.")
    try:
        res = service.load_test_data(scenario=req.scenario, dataset=req.dataset,
                                     csv_text=req.csv_text, csv_name=req.csv_filename)
    except Exception as e:
        log.exception("test data load failed")
        raise HTTPException(400, str(e))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    with last_scan_lock:
        last_scan.clear()
        last_scan.update(res.get("scan") or {})
    return res


@app.post("/api/testdata/upload")
def api_testdata_upload(req: TestDataLoadReq):
    if not req.csv_text:
        raise HTTPException(400, "No CSV content supplied.")
    return api_testdata_load(req)


@app.post("/api/testdata/control")
def api_testdata_control(req: ReplayControlReq):
    try:
        res = service.replay_control(req.action, req.index)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


@app.get("/api/testdata/current")
def api_testdata_current():
    res = service.replay_scan()
    if res.get("error"):
        raise HTTPException(400, res["error"])
    return res


# --------------------------------------------------------------------------
# NHTSA enrichment
# --------------------------------------------------------------------------
@app.get("/api/vehicle/enrichment")
async def api_vehicle_enrichment(vin: str = "", make: str = "", model: str = "",
                                 year: str = "", refresh: bool = False):
    vehicle = {"vin": vin.strip(), "make": make.strip(), "model": model.strip(), "year": year.strip()}
    if not (vehicle["vin"] or (vehicle["make"] and vehicle["model"] and vehicle["year"])):
        raise HTTPException(400, "Provide a VIN or year + make + model.")
    try:
        result = await asyncio.to_thread(data_fetcher.enrich_vehicle, vehicle, force=refresh, timeout=12.0)
    except Exception as e:
        log.warning("NHTSA enrichment failed: %s", e)
        raise HTTPException(502, f"NHTSA lookup failed: {e}")
    return result


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------
@app.get("/api/telemetry")
async def api_telemetry(request: Request, once: bool = False, interval: float = 1.0):
    """Server-Sent Events stream of live PIDs. Use ?once=true for a single JSON reading."""
    if once:
        return await asyncio.to_thread(service.read_live)

    interval = max(0.25, min(interval, 10.0))

    async def gen():
        yield "retry: 3000\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                data = await asyncio.to_thread(service.read_live)
            except Exception as e:
                data = {"error": str(e), "pids": {}}
            data["status"] = service.status()
            yield f"data: {json.dumps(data, default=str)}\n\n"
            await asyncio.sleep(interval if service.mode == "simulator" else max(interval, 0.5))

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/scan")
def api_scan():
    try:
        res = service.full_scan()
    except Exception as e:
        log.exception("scan failed")
        res = {"error": f"Scan failed: {e}"}
    if "error" not in res:
        with last_scan_lock:
            last_scan.clear()
            last_scan.update(res)
    return res


@app.get("/api/scan/last")
def api_scan_last():
    with last_scan_lock:
        return dict(last_scan) if last_scan else {}


@app.post("/api/clear")
def api_clear():
    try:
        res = service.clear_dtcs()
    except Exception as e:
        res = {"ok": False, "error": str(e)}
    if res.get("ok"):
        with last_scan_lock:
            last_scan.clear()
    return res


@app.post("/api/raw")
def api_raw(req: RawReq):
    try:
        return service.raw_command(req.command)
    except Exception as e:
        return {"ok": False, "error": str(e)}


# --------------------------------------------------------------------------
# AI
# --------------------------------------------------------------------------
@app.post("/api/diagnose")
def api_diagnose(req: DiagnoseReq):
    with last_scan_lock:
        cached_scan = dict(last_scan) if last_scan else None
    snapshot = req.snapshot or cached_scan
    if snapshot is None and service.mode in ("simulator", "obd", "ev", "test_data"):
        snapshot = service.full_scan()
        if "error" not in snapshot:
            with last_scan_lock:
                last_scan.clear()
                last_scan.update(snapshot)
    vehicle = req.vehicle.model_dump()

    # Live NHTSA context: recalls + owner complaints are injected into the
    # Gemini prompt.  Cached responses keep this fast and work offline.
    enrichment = req.enrichment
    if enrichment is None and req.use_enrichment:
        has_ymm = bool(vehicle.get("year") and vehicle.get("make") and vehicle.get("model"))
        if vehicle.get("vin") or has_ymm:
            try:
                enrichment = data_fetcher.enrich_vehicle(vehicle, timeout=10.0)
            except Exception as e:
                log.warning("NHTSA enrichment skipped: %s", e)
                enrichment = {"errors": [str(e)]}

    try:
        diagnosis = ai.diagnose(vehicle, req.symptoms, snapshot or {}, enrichment)
    except Exception as e:
        log.warning("diagnose failed: %s", e)
        raise HTTPException(status_code=502, detail=str(e))

    session = {
        "id": uuid.uuid4().hex[:12],
        "created": datetime.now().isoformat(timespec="seconds"),
        "vehicle": vehicle,
        "symptoms": req.symptoms,
        "snapshot": snapshot or {},
        "enrichment": enrichment,
        "diagnosis": diagnosis,
        "chat": [],
        "model": ai.model,
    }
    with store.lock:
        data = store.load()
        data["sessions"].insert(0, session)
        data["sessions"] = data["sessions"][:200]
        store.save(data)
    return {"session_id": session["id"], "diagnosis": diagnosis,
            "snapshot": snapshot, "enrichment": enrichment}


@app.post("/api/chat")
def api_chat(req: ChatReq):
    with store.lock:
        data = store.load()
    sess = next((s for s in data["sessions"] if s["id"] == req.session_id), None)
    if not sess:
        raise HTTPException(404, "Session not found - run 'Diagnose with AI' first.")
    context = ai.build_context(sess["vehicle"], sess["symptoms"], sess["snapshot"], sess.get("enrichment"))
    try:
        reply = ai.chat(context, sess["diagnosis"], sess.get("chat", []), req.message)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    now = datetime.now().isoformat(timespec="seconds")
    with store.lock:
        data = store.load()
        for s in data["sessions"]:
            if s["id"] == req.session_id:
                s.setdefault("chat", []).extend([
                    {"role": "user", "text": req.message, "ts": now},
                    {"role": "model", "text": reply, "ts": now},
                ])
        store.save(data)
    return {"reply": reply}


# --------------------------------------------------------------------------
# Sessions & profiles
# --------------------------------------------------------------------------
@app.get("/api/sessions")
def api_sessions():
    with store.lock:
        data = store.load()
    return [{
        "id": s["id"], "created": s["created"], "vehicle": s["vehicle"],
        "symptoms": s.get("symptoms", "")[:120],
        "dtcs": [d["code"] for d in (s.get("snapshot") or {}).get("stored_dtcs", [])],
        "turns": len(s.get("chat", [])) // 2,
    } for s in data["sessions"]]


@app.get("/api/sessions/{sid}")
def api_session(sid: str):
    with store.lock:
        data = store.load()
    s = next((s for s in data["sessions"] if s["id"] == sid), None)
    if not s:
        raise HTTPException(404, "Session not found")
    return s


@app.delete("/api/sessions/{sid}")
def api_session_delete(sid: str):
    with store.lock:
        data = store.load()
        data["sessions"] = [s for s in data["sessions"] if s["id"] != sid]
        store.save(data)
    return {"ok": True}


@app.get("/api/profiles")
def api_profiles():
    with store.lock:
        return store.load()["profiles"]


@app.post("/api/profiles")
def api_profile_save(req: ProfileReq):
    v = req.vehicle.model_dump()
    name = req.name or " ".join(x for x in (v["year"], v["make"], v["model"], v["engine"]) if x) or "Unnamed vehicle"
    with store.lock:
        data = store.load()
        pid = req.id or uuid.uuid4().hex[:10]
        data["profiles"] = [p for p in data["profiles"] if p["id"] != pid]
        data["profiles"].insert(0, {"id": pid, "name": name, "vehicle": v})
        store.save(data)
    return {"id": pid, "name": name, "vehicle": v}


@app.delete("/api/profiles/{pid}")
def api_profile_delete(pid: str):
    with store.lock:
        data = store.load()
        data["profiles"] = [p for p in data["profiles"] if p["id"] != pid]
        store.save(data)
    return {"ok": True}


# --------------------------------------------------------------------------
# Settings (.env)
# --------------------------------------------------------------------------
@app.get("/api/settings")
def api_settings():
    k = ai.api_key()
    return {
        "has_key": bool(k),
        "masked_key": (k[:4] + "…" + k[-4:]) if k and len(k) > 10 else ("set" if k else ""),
        "model": ai.model,
    }


@app.post("/api/settings")
def api_settings_save(req: SettingsReq):
    key = req.api_key.strip()
    if not ENV_PATH.exists():
        ENV_PATH.touch()
    if key:
        if any(c in key for c in "\r\n\"' "):
            raise HTTPException(400, "Invalid API key format")
        set_key(str(ENV_PATH), "GEMINI_API_KEY", key, quote_mode="never")
        os.environ["GEMINI_API_KEY"] = key
    if req.model:
        m = req.model.strip()
        if not MODEL_NAME_RE.fullmatch(m):
            raise HTTPException(400, "Invalid model name format")
        set_key(str(ENV_PATH), "GEMINI_MODEL", m, quote_mode="never")
        os.environ["GEMINI_MODEL"] = m
    ai.reset()
    return api_settings()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="info")
