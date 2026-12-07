# STEERING.md — Architecture Principles, Trade-offs & Roadmap

This document defines the guiding principles and product direction for **OBD2 AI Diagnostic**. Consult it before proposing large refactors, new dependencies, or architectural shifts.

---

## 1. Core Product Vision

Build the simplest, most trustworthy **local-first diagnostic copilot** for DIY car owners and technicians—working equally well on:
1. **Gas & Hybrid vehicles** (standard OBD-II), and
2. **Full Electric Vehicles** (manufacturer UDS / ISO-TP / CAN battery diagnostics),

while remaining a **one-click installable desktop PWA on Windows/macOS/Linux** that runs with zero cloud lock-in (aside from optional Gemini API diagnoses and cached NHTSA safety lookups).

---

## 2. Architectural Principles

### Local-First & Zero Infrastructure
- **No external databases or Docker required.** All user state lives in human-readable `sessions.json` (written atomically via temp file + `os.replace` under `store.lock`), `.env`, and optional cached NHTSA lookups in `test_data/cache/nhtsa/`.
- **Single-process deployment.** FastAPI serves the JSON/SSE API, `static/index.html`, `/manifest.webmanifest`, and `/sw.js` on `127.0.0.1:8000`.
- **Zero-build frontend & PWA.** Vanilla HTML/CSS/JS with inline SVG gauges, local PNG/SVG icons, and a hand-written Service Worker keeps startup instant and eliminates Node/webpack friction on Windows machines.

### Hardware Resilience First
- Cheap **ELM327 v2.1 clones** are notoriously slow, drop multi-frame responses, and reject certain AT commands.
- Design rule: **degrade gracefully, never crash.**
  - Use `obd.OBD(..., fast=False)` for standard OBD-II.
  - If the adapter responds but the vehicle ECU does not (ignition off, or non-OBD EV), fall back to **Adapter-only (raw)** mode so the AT/CAN console remains usable.
  - Surface adapter limitations honestly in EV profile metadata (`adapter_notes`) rather than failing silently.

### Data-Driven Vehicle Support
- EV battery protocols differ by every manufacturer and sometimes by firmware version.
- Never hardcode per-model byte math in Python. Put CAN headers, request sequences, Torque-Pro formulas, and confidence levels in declarative JSON files under `ev_profiles/`.
- Always expose raw hex responses in the UI (`Raw ECU Hex Responses`) so users can verify or calibrate experimental profiles against real cars.

### Explicit Safety Boundaries
- **Destructive / stateful vehicle commands** (`CLEAR_DTC` Mode `04` / UDS `0x14`) must always require explicit user confirmation in the UI and warn about readiness-monitor resets.
- **High-Voltage EV safety** is non-negotiable in AI prompts: clearly separate owner-safe checks (scan logs, 12V testing, charging behavior, visual checks) from certified HV technician procedures.
- **Input & cache safety:** Formula evaluation uses a bounded Python AST whitelist (no `eval`/`exec`, capped exponent/shifts); CSV uploads disable local path resolution (`allow_path=False`); raw serial commands and `.env` settings are strictly validated; HTML output escapes untrusted strings; Service Worker never caches `/api/*`.

---

## 3. Intentional Trade-offs

| Decision | Why We Chose It | When to Revisit |
| --- | --- | --- |
| **Single-file `static/index.html`** (~1,300 lines) | Zero build step, trivial Windows distribution, fast load | Split into native browser ES modules (`static/js/*.js`) if the UI grows past ~1,500 lines and becomes hard to maintain |
| **JSON file (`sessions.json`)** | Easy backup/inspection, zero DB setup | Only migrate to SQLite if users store thousands of sessions or multi-hour high-frequency telemetry logs |
| **SSE (`/api/telemetry`) over WebSocket** | Simpler unidirectional live stream, automatic browser reconnect, trivial curl debugging | Switch to WebSocket only if bidirectional low-latency streaming (e.g., interactive live bi-directional actuator tests) is added |
| **Stateless AI calls rebuilt from session** | Chat context survives server restarts and is inspectable/editable in `sessions.json` | Add context summarization only if follow-up chats routinely exceed ~20 turns |
| **Localhost-first PWA (no TLS cert manager)** | `http://127.0.0.1:8000` is already a browser Secure Context, enabling standalone desktop install with zero cert UX | Add optional local HTTPS/mDNS only if mobile/tablet LAN installation becomes a primary workflow |

---

## 4. Steering & Roadmap (Inspired by `provrb/obdium` & Community Needs)

### Implemented
- [x] ICE & Hybrid OBD-II (Modes `01`, `02`, `03`, `04`, `07`, `0A`) + Simulator
- [x] Direct ELM327 ISO-TP / UDS / Passive CAN EV engine + 7 EV profiles + EV Simulator
- [x] Test Data / CSV Replay UI (`replay_service.py`, built-in `test_data/scenarios/*.json`, Car Scanner / Torque Pro CSV upload, play/pause/step/scrub controls)
- [x] Cached NHTSA vPIC VIN Decode, Open Recalls & Owner Complaints UI + automatic AI prompt cross-referencing (`data_fetcher.py`)
- [x] Installable Progressive Web App (`/manifest.webmanifest`, `/sw.js`, SVG/PNG/maskable icons, `beforeinstallprompt` install button, offline shell banner)
- [x] Live Min/Max gauge tracking + HV Cell Voltage Balance chart + Raw Hex debug view
- [x] Shareable diagnostic reports (Export `.txt` and `.json`)
- [x] ASE Master Tech & ASE L3/xEV Gemini integration with stateful follow-up chat
- [x] Full `Makefile` validation pipeline across all 7 backend modules + frontend/SW (`build`, `lint`, `test`, `security`, `e2e`)

### Recommended Next Milestones (In Priority Order)
1. **Live Mode `09 02` VIN Auto-Read & Form Auto-Fill:** Read VIN directly from the vehicle ECU during scan and auto-populate Year/Make/Model/Engine fields from NHTSA vPIC decode results (extending the existing NHTSA panel).
2. **Built-in MCP Server (Opt-in):** Expose read-only live telemetry and DTC scans over Model Context Protocol (keeping `clear` and `raw` gated behind an explicit user toggle), allowing external agents (Gemini CLI, Claude Code, Cursor) to inspect a connected vehicle live.
3. **COM Port ELM327 Auto-Probing:** Add an opt-in "Probe Adapters" action on `/api/ports` that tests `ATI` on candidate ports and badges responding ELM327/STN devices at the top of the dropdown.
4. **Expanded Community EV Profiles & Parser Unification:** Add verified profiles for Rivian, Ford Mustang Mach-E / F-150 Lightning, Polestar/Volvo CMA, and BYD with real-vehicle hex fixtures, and either integrate standalone `obd_parser.py` into live raw decoding or retire it.
5. **Frontend ES-Module Split & Per-Client Replay Cursors:** Split `static/index.html` into zero-build native ES modules once past ~1,500 lines and isolate replay cursor state per client session.
