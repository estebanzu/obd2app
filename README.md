# OBD2 AI Diagnostic — Gemini Mechanic

A locally hosted, installable **Progressive Web App (PWA)** for **OBD-II & Electric Vehicle (EV) Diagnostics**, built with Python (FastAPI), vanilla HTML/JS/CSS, `python-OBD`, a custom ISO-TP/UDS EV engine, NHTSA safety enrichment, and the official Google Gemini SDK (`google-genai`).

- **Zero external databases:** Vehicle profiles and diagnostic chat history live in local `sessions.json`; NHTSA responses cache locally in `test_data/cache/nhtsa/`.
- **Installable PWA:** Includes a Web App Manifest (`/manifest.webmanifest`), PNG/SVG/maskable icons, an in-app Install button (`beforeinstallprompt`), and a root-scoped Service Worker (`/sw.js`) that caches the app shell while bypassing live `/api/*` and SSE calls.
- **Gas, Hybrid, and Full Electric Vehicles:** Standard OBD-II (Modes `01`/`02`/`03`/`04`/`07`/`0A`) plus declarative EV profiles (UDS Mode `21`/`22`, ISO-TP multi-frame, passive CAN sniffing, UDS `0x19`/`0x14` DTCs).
- **Desk-testable without a car:** Built-in **ICE Simulator** (`P0171`/`P0300`), **EV Simulator** (98-cell HV pack with weak cell `#37`, `P0A7F`/`P0AFA`), and **Test Data / CSV Replay** mode (built-in scenarios, GitHub OBD-II logs, or uploaded Car Scanner / Torque Pro CSVs).
- **Live NHTSA Safety Enrichment:** Cross-references VIN decodes (vPIC), open safety recall campaigns, and top owner complaints directly in the UI and Gemini diagnostic prompt.
- **ASE Master Technician & L3/xEV AI Coach:** Powered by `gemini-2.5-flash` with full telemetry + NHTSA context and stateful follow-up chat.

---

## Architecture

```mermaid
flowchart LR
    UI["Browser PWA Dashboard\n(static/index.html + sw.js)"]
    API["FastAPI Server\n(app.py)"]
    OBD["OBD2 Hardware Manager\n(obd_service.py)"]
    EV["EV UDS / ISO-TP / CAN Engine\n(ev_service.py)"]
    REPLAY["Scenario / CSV Replay\n(replay_service.py)"]
    DATA["NHTSA & CSV Data Layer\n(data_fetcher.py)"]
    PROFS["EV Profiles\n(ev_profiles/*.json)"]
    AI["Gemini AI Mechanic\n(ai_service.py)"]
    STORE["Local Storage\n(sessions.json, .env, test_data/cache/)"]
    HW["USB / BT ELM327 Adapter\n(Windows COM / Linux tty)"]
    NHTSA["NHTSA vPIC / Recalls / Complaints"]
    GEMINI["Google Gemini API\n(gemini-2.5-flash)"]

    UI <-->|"REST + SSE (/api/telemetry)"| API
    API --> OBD
    API --> DATA
    API --> AI
    API <--> STORE
    OBD -->|"Gas / Hybrid (python-OBD)"| HW
    OBD -->|"Electric (EV mode)"| EV
    OBD -->|"Test Data / CSV"| REPLAY
    REPLAY --> DATA
    EV --> PROFS
    EV -->|"Raw pyserial (ISO-TP / ATMA)"| HW
    DATA -->|"Cached JSON"| NHTSA
    AI -->|"google-genai SDK"| GEMINI
```

### Diagnostic & AI Sequence Flow

```mermaid
sequenceDiagram
    participant U as User (Browser PWA)
    participant A as FastAPI (app.py)
    participant O as OBD / EV / Replay Service
    participant N as NHTSA (data_fetcher.py)
    participant G as Gemini (gemini-2.5-flash)
    participant S as sessions.json

    U->>A: POST /api/connect (COM port, Simulator, or Test Data/CSV)
    A->>O: Initialize ELM327 (fast=False), EV UDS/CAN, or CSV replay
    O-->>U: Live telemetry via SSE (/api/telemetry)
    U->>A: POST /api/scan (Full Diagnostic Scan)
    A->>O: Query Mode 03/07/0A/02/01 or UDS 22/19 + Cell Blocks
    O-->>U: DTCs, Freeze Frame / HV Cell Balance, PID Snapshot
    U->>A: POST /api/diagnose (Vehicle + Symptoms + Snapshot)
    A->>N: Fetch/cache NHTSA VIN decode, recalls & owner complaints
    A->>G: ASE Master Tech / L3 xEV Prompt + Telemetry + NHTSA Context
    G-->>A: Structured Markdown Diagnosis
    A->>S: Save session (context + diagnosis + chat history)
    A-->>U: Render Markdown + Enable Follow-up Chat (/api/chat)
```

---

## Quick Start

### Windows (One-Click Launcher)
1. Double-click **`start.bat`**.
   - Creates `.venv`, installs runtime dependencies, seeds `.env`, starts `http://127.0.0.1:8000`, and opens your browser automatically.
2. Click **⚙ Settings** in the top-right corner and paste your `GEMINI_API_KEY` (from [aistudio.google.com/apikey](https://aistudio.google.com/apikey)).
3. Choose **Live ELM327** (COM port or **Demo / Simulator Mode** for Gas/Hybrid or EV) or **Test Data / CSV** to replay scenarios/CSV logs at your desk.
4. *(Optional)* Click **⬇ Install App** in the header (or the browser address-bar install icon on `http://127.0.0.1:8000`) to install as a standalone desktop PWA.

### Linux / macOS (Makefile)
```bash
make setup       # Create .venv and install runtime + dev dependencies
make start       # Serve backend + frontend PWA at http://127.0.0.1:8000
```

For live auto-reload during development:
```bash
make dev
```

*(Note: Mobile/tablet PWA installation over a LAN IP such as `http://192.168.x.x:8000` requires HTTPS; desktop loopback `http://127.0.0.1:8000` / `http://localhost:8000` is a browser Secure Context and installs directly.)*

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
| `/` | `GET` | Serves the single-page dark-mode PWA dashboard (`static/index.html`) |
| `/manifest.webmanifest` / `/sw.js` | `GET` | PWA Web App Manifest and root-scoped Service Worker (`Service-Worker-Allowed: /`) |
| `/api/ports` | `GET` | Lists available `COM`/serial ports with hardware descriptions |
| `/api/status` | `GET` | Current connection mode, vehicle type, EV profile, and replay status |
| `/api/ev/profiles` | `GET` | Lists and validates all `ev_profiles/*.json` decoders |
| `/api/connect` / `/api/disconnect` | `POST` | Connects/disconnects ELM327 (ICE or EV), Simulator, or Test Data mode |
| `/api/telemetry` | `GET` | Live PID stream via Server-Sent Events (`?once=true` for single JSON) |
| `/api/scan` / `/api/scan/last` | `POST` / `GET` | Runs full scan (Modes `03`/`07`/`0A`/`02`/`01` or EV UDS + Cells) / fetches last cached scan |
| `/api/clear` | `POST` | Clears DTCs (`Mode 04` / `UDS 0x14`) after UI confirmation |
| `/api/raw` | `POST` | Sends raw AT or hex commands (`ATZ`, `ATRV`, `ATSH 7E4`, `220101`) |
| `/api/testdata/scenarios` / `/api/testdata/datasets` | `GET` | Lists built-in replay scenarios and downloaded external CSV datasets |
| `/api/testdata/load` / `/api/testdata/upload` | `POST` | Loads a scenario, external dataset, or uploaded CSV log into replay mode |
| `/api/testdata/control` / `/api/testdata/state` / `/api/testdata/current` | `POST` / `GET` | Playback controls (`play`/`pause`/`step`/`prev`/`seek`), replay state, and current row snapshot |
| `/api/vehicle/enrichment` | `GET` | Cached NHTSA vPIC VIN decode, open recall campaigns, and owner complaints |
| `/api/diagnose` / `/api/chat` | `POST` | Gemini diagnosis (with optional NHTSA context) and stateful follow-up Q&A |
| `/api/sessions` / `/api/profiles` | `GET`/`POST`/`DELETE` | Local `sessions.json` history and saved vehicle profiles |
| `/api/settings` | `GET`/`POST` | Reads/writes validated `GEMINI_API_KEY` and `GEMINI_MODEL` in `.env` |

---

## Development & Validation

Run `make help` to see all targets:

```bash
make build       # Compile all Python modules, verify imports, validate EV JSONs + PWA manifest/JS
make lint        # Run ruff linter across all Python sources & tests + frontend/SW JS check
make test        # Run pytest unit & FastAPI integration tests
make e2e         # Run Playwright browser E2E tests (ICE, EV, Test Data, NHTSA, and PWA flows)
make security    # Run bandit (SAST), pip-audit (CVEs), and secret/eval hygiene checks
make sanity      # Fast sanity gate (build -> lint -> test)
make ci          # Full read-only CI pipeline (alias for validate)
make hooks       # Install tracked Git pre-commit hook (.githooks/pre-commit -> make sanity)
make validate    # Run the entire CI pipeline (build -> lint -> test -> security -> e2e)
make clean       # Remove caches and temp artifacts
```

---

## Repository Layout

```text
.
├── app.py                  # FastAPI server, PWA routes, SSE stream, locked sessions.json & .env
├── obd_service.py          # Hardware manager (python-OBD, ICE simulator, raw AT console, EV/replay delegation)
├── ev_service.py           # Direct ELM327 ISO-TP/UDS/CAN engine, bounded AST formula evaluator, EV simulator
├── ai_service.py           # google-genai client with ASE Master Tech & L3/xEV prompts + NHTSA context
├── replay_service.py       # Scenario & CSV log replay controller wired into OBDService
├── data_fetcher.py         # CSV normalizer, public GitHub OBD-II log fetcher, cached NHTSA vPIC/recalls/complaints
├── obd_parser.py           # Standalone pure ELM327/OBD-II hex parser (unit-tested; not yet wired into runtime)
├── static/
│   ├── index.html          # Self-contained dark-mode PWA dashboard (vanilla JS/CSS + SVG gauges/charts)
│   ├── manifest.webmanifest # PWA Web App Manifest
│   ├── sw.js               # Root-scoped Service Worker (app-shell cache, strict /api/* bypass)
│   └── icons/              # SVG, 192px/512px PNG, maskable 512px PNG, and Apple Touch icons
├── ev_profiles/            # Data-driven EV decoding profiles (*.json) + _custom_template.json
├── test_data/scenarios/    # Built-in diagnostic replay scenarios (cache/ and external/ are gitignored)
├── tests/                  # Unit, API integration, NHTSA, parser, AI quality, and Playwright E2E tests
├── Makefile                # Build, start, lint, test, e2e, security, validate targets
├── start.bat               # Windows one-click launcher (CRLF)
├── requirements.txt        # Runtime-only dependencies
├── requirements-dev.txt    # Dev, test, lint, and security dependencies
├── pyproject.toml          # Ruff configuration
├── pytest.ini              # Pytest configuration
├── .env.example            # Environment variable template
├── AGENTS.md               # Guide for AI coding agents working in this repository
└── STEERING.md             # Architectural principles, safety guardrails, and roadmap
```

---

## Safety Disclaimer

- **High-Voltage (EV/Hybrid) Systems:** Never open a high-voltage battery pack, disconnect orange HV cables, or probe HV circuits unless you are a certified HV technician with Class 0 insulated PPE and a CAT III/IV 1000 V meter.
- **Clearing Codes:** Sending `CLEAR_DTC` (Mode `04`) resets emissions readiness monitors and erases freeze-frame data. Always capture a scan before clearing.
