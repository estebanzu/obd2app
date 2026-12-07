# OBD2 AI Diagnostic — Gemini Mechanic

A locally hosted, AI-powered **OBD-II & Electric Vehicle (EV) Diagnostic Desktop Web App** built with Python (FastAPI), vanilla HTML/JS/CSS, `python-OBD`, a custom ISO-TP/UDS EV engine, and the official Google Gemini SDK (`google-genai`).

- **Zero external databases:** Vehicle profiles and diagnostic chat history are stored locally in `sessions.json`.
- **Works with Gas, Hybrid, and Full Electric Vehicles:** Standard OBD-II (Modes `01`/`02`/`03`/`04`/`07`/`0A`) plus manufacturer-specific EV profiles (UDS Mode `21`/`22`, ISO-TP multi-frame, passive CAN sniffing, UDS `0x19`/`0x14` DTCs).
- **Desk-testable without a car:** Built-in **ICE Simulator** (`P0171` lean + `P0300` misfire) and **EV Simulator** (98-cell HV pack with weak cell `#37`, `P0A7F`/`P0AFA`).
- **ASE Master Technician & L3/xEV AI Coach:** Powered by `gemini-2.5-flash` with full telemetry context and multi-turn follow-up chat.

---

## Architecture

```mermaid
flowchart LR
    UI["Browser Dashboard\n(static/index.html)"]
    API["FastAPI Server\n(app.py)"]
    OBD["OBD2 Hardware Manager\n(obd_service.py)"]
    EV["EV UDS / ISO-TP / CAN Engine\n(ev_service.py)"]
    PROFS["EV Profiles\n(ev_profiles/*.json)"]
    AI["Gemini AI Mechanic\n(ai_service.py)"]
    STORE["Local Storage\n(sessions.json & .env)"]
    HW["USB / BT ELM327 Adapter\n(Windows COM / Linux tty)"]
    GEMINI["Google Gemini API\n(gemini-2.5-flash)"]

    UI <-->|"REST + SSE (/api/telemetry)"| API
    API --> OBD
    API --> AI
    API <--> STORE
    OBD -->|"Gas / Hybrid (python-OBD)"| HW
    OBD -->|"Electric (EV mode)"| EV
    EV --> PROFS
    EV -->|"Raw pyserial (ISO-TP / ATMA)"| HW
    AI -->|"google-genai SDK"| GEMINI
```

### Diagnostic & AI Sequence Flow

```mermaid
sequenceDiagram
    participant U as User (Browser)
    participant A as FastAPI (app.py)
    participant O as OBD / EV Service
    participant G as Gemini (gemini-2.5-flash)
    participant S as sessions.json

    U->>A: POST /api/connect (COM port or Simulator, ICE/EV)
    A->>O: Initialize ELM327 (fast=False) or EV UDS/CAN session
    O-->>U: Live telemetry via SSE (/api/telemetry)
    U->>A: POST /api/scan (Full Diagnostic Scan)
    A->>O: Query Mode 03/07/0A/02/01 or UDS 22/19 + Cell Blocks
    O-->>U: DTCs, Freeze Frame / HV Cell Balance, PID Snapshot
    U->>A: POST /api/diagnose (Vehicle + Symptoms + Snapshot)
    A->>G: ASE Master Tech / L3 xEV Prompt + JSON Telemetry
    G-->>A: Structured Markdown Diagnosis
    A->>S: Save session (context + diagnosis + chat history)
    A-->>U: Render Markdown + Enable Follow-up Chat (/api/chat)
```

---

## Quick Start

### Windows (One-Click Launcher)
1. Double-click **`start.bat`**.
   - Creates `.venv`, installs dependencies, seeds `.env`, starts `http://127.0.0.1:8000`, and opens your browser automatically.
2. Click **⚙ Settings** in the top-right corner and paste your `GEMINI_API_KEY` (from [aistudio.google.com/apikey](https://aistudio.google.com/apikey)).
3. Toggle **Demo / Simulator Mode** (Gas/Hybrid or Electric EV) to test at your desk, or select your ELM327 `COM` port and click **Connect**.

### Linux / macOS (Makefile)
```bash
make setup       # Create .venv and install runtime + dev dependencies
make start       # Serve backend + frontend at http://127.0.0.1:8000
```

For live auto-reload during development:
```bash
make dev
```

---

## Electric Vehicle (EV) Support

EVs rarely expose battery data over standard emissions OBD-II PIDs. Switch the sidebar selector to **⚡ Electric (EV)** to use the direct ISO-TP/UDS/CAN engine (`ev_service.py`) and JSON profiles in `ev_profiles/`:

| Profile | Vehicles | Method | Adapter Notes |
| --- | --- | --- | --- |
| `hyundai_kia_64kwh` | Kona Electric, Niro EV, Soul EV (39/64 kWh) | UDS `7E4 -> 7EC` (`220101`–`220105`) | Works with most ELM327 v1.5+/v2.1 |
| `hyundai_kia_egmp` | Ioniq 5/6, Kia EV6, Genesis GV60 (800 V) | UDS `7E4 -> 7EC` (up to 192 cells) | Quality adapter recommended for multi-frame |
| `nissan_leaf` | Leaf ZE0 / AZE0 / ZE1 (24–62 kWh) | KWP `79B -> 7BB` (`2101`, `2102`, `2104`) | Needs custom flow control (`ATFCSH`/`ATFCSM`) |
| `chevy_bolt` | Bolt EV / Bolt EUV (60–66 kWh) | GM Mode 22 `7E4 -> 7EC` | Single-frame; works on most clones |
| `tesla_model3y` | Model 3 / Model Y | Passive CAN sniffing (`ATMA` + `ATCRA`) | Requires Tesla diagnostic harness cable |
| `vw_meb` | VW ID.3/4/5, Enyaq, Q4 e-tron | 29-bit CAN UDS (`17FC007B -> 17FE007B`) | Needs 29-bit `ATCP` support (OBDLink/vLinker) |
| `generic_ev` | Any EV supporting standard OBD-II | Standard Mode `01` (`015B`, `0142`) + `03`/`07` | Any ELM327 |

**Adding a custom EV:** Copy `ev_profiles/_custom_template.json` to `ev_profiles/my_car.json`, edit the CAN headers and Torque-Pro style formulas, and click **⟳** next to the EV Profile dropdown.

---

## Key Features & API Endpoints

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/` | `GET` | Serves the single-page dark-mode dashboard (`static/index.html`) |
| `/api/ports` | `GET` | Lists available `COM`/serial ports with hardware descriptions |
| `/api/ev/profiles` | `GET` | Lists and validates all `ev_profiles/*.json` decoders |
| `/api/connect` / `/api/disconnect` | `POST` | Connects/disconnects ELM327 (ICE or EV) or Simulator |
| `/api/telemetry` | `GET` | Live PID stream via Server-Sent Events (`?once=true` for single JSON) |
| `/api/scan` | `POST` | Full scan: Stored (`03`), Pending (`07`), Permanent (`0A`), Freeze Frame (`02`), or EV UDS + Cells |
| `/api/clear` | `POST` | Clears DTCs (`Mode 04` / `UDS 0x14`) after UI confirmation |
| `/api/raw` | `POST` | Sends raw AT or hex commands (`ATZ`, `ATRV`, `ATSH 7E4`, `220101`) |
| `/api/diagnose` / `/api/chat` | `POST` | Gemini diagnosis and stateful follow-up Q&A |
| `/api/sessions` / `/api/profiles` | `GET`/`POST`/`DELETE` | Local `sessions.json` history and saved vehicle profiles |
| `/api/settings` | `GET`/`POST` | Reads/writes `GEMINI_API_KEY` and `GEMINI_MODEL` in `.env` |

---

## Development & Validation

Run `make help` to see all targets:

```bash
make build       # Compile Python modules, verify imports, validate EV JSON profiles & JS syntax
make lint        # Run ruff linter + frontend JS check
make test        # Run pytest unit & FastAPI integration tests
make e2e         # Run Playwright browser E2E tests (ICE + EV simulator flows)
make security    # Run bandit (SAST), pip-audit (CVEs), and secret/eval hygiene checks
make validate    # Run the entire CI pipeline (build -> lint -> test -> security -> e2e)
make clean       # Remove caches and temp artifacts
```

---

## Repository Layout

```text
.
├── app.py                  # FastAPI server, SSE stream, sessions.json & .env management
├── obd_service.py          # Hardware manager (python-OBD, ICE simulator, raw AT console)
├── ev_service.py           # Direct ELM327 ISO-TP/UDS/CAN engine, formula evaluator, EV simulator
├── ai_service.py           # google-genai client with ASE Master Tech & L3/xEV prompts
├── obd_parser.py           # Pure ELM327/OBD-II response decoding helpers
├── replay_service.py       # Scenario & CSV log replay layer
├── data_fetcher.py         # External OBD-II CSV & NHTSA vPIC/recalls helper
├── static/index.html       # Self-contained dark-mode dashboard (vanilla JS/CSS + SVG gauges/charts)
├── ev_profiles/            # Data-driven EV decoding profiles (*.json) + _custom_template.json
├── test_data/scenarios/    # Built-in diagnostic replay scenarios
├── tests/                  # Unit, API integration, and Playwright E2E tests
├── Makefile                # Build, start, lint, test, e2e, security, validate targets
├── start.bat               # Windows one-click launcher
├── requirements.txt        # Runtime dependencies
├── requirements-dev.txt    # Dev, test, lint, and security dependencies
├── AGENTS.md               # Guide for AI coding agents working in this repository
└── STEERING.md             # Architectural principles, safety guardrails, and roadmap
```

---

## Safety Disclaimer

- **High-Voltage (EV/Hybrid) Systems:** Never open a high-voltage battery pack, disconnect orange HV cables, or probe HV circuits unless you are a certified HV technician with Class 0 insulated PPE and a CAT III/IV 1000 V meter.
- **Clearing Codes:** Sending `CLEAR_DTC` (Mode `04`) resets emissions readiness monitors and erases freeze-frame data. Always capture a scan before clearing.
