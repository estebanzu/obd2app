# AGENTS.md — Guide for AI Coding Agents

This file tells AI coding agents how this repository is structured, how to verify changes, and which invariants must never be broken.

---

## 1. Project Overview

A locally hosted, installable **AI-powered OBD-II & EV Diagnostic PWA** for Windows (and Linux/macOS dev):
- **Backend:** Python 3.10+, FastAPI, `uvicorn`, `pyserial`, `obd` (`python-OBD`), `google-genai`.
- **Frontend / PWA:** Single-file vanilla HTML/CSS/JS dashboard at `static/index.html` plus `static/manifest.webmanifest`, `static/sw.js`, and `static/icons/*` (zero Node bundler or build step required at runtime).
- **Persistence:** Local files only — `sessions.json` (vehicle profiles & chat history), `.env` (`GEMINI_API_KEY`, `GEMINI_MODEL`), and gitignored `test_data/cache/` (cached NHTSA API responses) + `test_data/external/` (optional downloaded CSV logs). No external database.

---

## 2. File Map

| File | Responsibility |
| --- | --- |
| `app.py` | FastAPI routes (OBD/EV/replay/NHTSA/AI/sessions/settings), PWA manifest & `/sw.js` routes, SSE `/api/telemetry`, locked atomic `sessions.json` store |
| `obd_service.py` | Serial port discovery, `python-OBD` (`fast=False`) wrapper, ICE Simulator, raw AT console, delegation to `ev_service` and `replay_service` |
| `ev_service.py` | Direct ELM327 `ELMLink`, ISO-TP frame reassembly, UDS `21`/`22`/`19`/`14`, passive CAN `ATMA`, bounded safe AST formula evaluator, EV Simulator |
| `ai_service.py` | `google-genai` wrapper (`gemini-2.5-flash`), ICE (ASE Master Tech) & EV (ASE L3/xEV) prompts, NHTSA prompt formatting, stateless-per-call chat reconstruction |
| `replay_service.py` | Core runtime Test Data / scenario / CSV replay controller wired into `obd_service.py` and `/api/testdata/*` |
| `data_fetcher.py` | Core runtime NHTSA vPIC/recalls/complaints client (with disk cache), forgiving Car Scanner/Torque CSV normalizer, CLI external dataset fetcher |
| `obd_parser.py` | Standalone pure ELM327/OBD-II hex parser (covered by `tests/test_obd_parser.py`; not currently imported by the runtime server) |
| `obd2_find_device.py` | Standalone WiFi ELM327 discovery CLI (subnet ping scan + `ATI` probe on port 35000; not imported by the runtime server) |
| `static/index.html` | Dark-mode PWA dashboard, dynamic ICE/EV SVG gauges + min/max, HV cell bar chart, Test Data replay controls, NHTSA panel, raw console drawer, markdown renderer, modals |
| `static/manifest.webmanifest`, `static/sw.js`, `static/icons/` | PWA Web App Manifest, root-scoped Service Worker (caches shell/icons only; strict `/api/*` bypass), SVG/PNG/maskable/Apple icons |
| `ev_profiles/*.json` | Declarative EV CAN/UDS decoders (files prefixed with `_` are templates and ignored at runtime) |
| `tests/conftest.py` | Shared pytest fixtures isolating `app.store`, `app.ENV_PATH`, and `data_fetcher.CACHE_DIR` into `tmp_path` |
| `tests/test_api.py`, `tests/test_api_endpoints.py` | FastAPI `TestClient` integration tests (ICE/EV simulators, security guards, PWA assets, Test Data/replay, AI prompt payload) |
| `tests/test_ev_service.py` | Unit + FakeELM ISO-TP/UDS/Tesla CAN protocol and formula safety tests |
| `tests/test_nhtsa_enrichment.py`, `tests/test_obd_parser.py`, `tests/test_ai_diagnostic_quality.py` | NHTSA offline/cache tests, pure OBD parser tests, and AI prompt/quality tests |
| `tests/e2e/test_dashboard_e2e.py` | Playwright browser E2E tests for ICE, EV, and PWA manifest/Service Worker flows |
| `Makefile` | Canonical build, start, lint, test, e2e, security, and validation commands across all 8 backend Python modules + frontend/SW JS |
| `start.bat` | Windows one-click launcher (keep CRLF line endings!) |

---

## 3. Standard Commands

Always use the `Makefile` targets rather than ad-hoc commands:

```bash
make build       # Compile all 8 Python modules, check app import (deprecation warnings = errors), validate EV JSONs + PWA manifest/JS/sw.js
make lint        # ruff check (all Python sources + tests) + frontend/SW JS check
make test        # Unit & FastAPI integration tests (pytest)
make e2e         # Playwright E2E browser tests (spins up an ephemeral server on a free port)
make security    # bandit (SAST across all 8 Python modules) + pip-audit (CVEs) + secret & eval/exec hygiene checks
make sanity      # Fast sanity gate (build -> lint -> test), also run by .githooks/pre-commit
make ci          # Full read-only CI pipeline (alias for validate)
make hooks       # Install tracked Git pre-commit hook (core.hooksPath=.githooks)
make validate    # Full gate: build -> lint -> test -> security -> e2e
```

**Rule:** Before declaring any code change complete, run `make validate` and confirm all checks pass with zero errors.

---

## 4. Non-Negotiable Invariants

1. **Never crash the server on flaky ELM327 hardware:**
   - Always connect `python-OBD` with `fast=False` and explicit timeouts.
   - Catch serial/OBD exceptions per-command and return structured JSON errors/warnings rather than unhandled 500s.
   - Always release the serial port on disconnect and FastAPI lifespan shutdown.
2. **Safe input & formula evaluation only:**
   - Never introduce `eval()`, `exec()`, or `compile()` anywhere. All EV profile formulas must go through the bounded AST whitelist in `ev_service.eval_formula()` (including exponent and bit-shift caps).
   - Untrusted HTTP `csv_text` uploads must always pass `allow_path=False` to `data_fetcher.parse_obd_csv()` so user strings can never read arbitrary local files.
   - Validate both `GEMINI_API_KEY` and `GEMINI_MODEL` before writing to `.env`.
3. **Never commit secrets or user/runtime data:**
   - `.env`, `sessions.json`, `.venv/`, `test_data/cache/`, `test_data/external/`, and caches must remain in `.gitignore`.
   - Tests must always isolate `app.store`, `app.ENV_PATH`, and `data_fetcher.CACHE_DIR` in `tmp_path` so running tests never mutates local user state.
4. **High-Voltage (EV) AI safety:**
   - Keep the HV safety guardrails in `ai_service.py` intact: never instruct untrained owners to open HV packs, unplug orange cables, or probe HV circuits.
5. **Windows & PWA compatibility:**
   - Keep `start.bat` with CRLF (`\r\n`) line endings and standard Windows `venv` + `pip` installing runtime-only `requirements.txt` (do not require `uv` or test deps in `start.bat`).
   - Keep `static/index.html` and `static/sw.js` zero-build (vanilla JS/CSS, no external CDN dependencies required for core UI rendering).
   - Never cache `/api/*` responses in `static/sw.js` (especially SSE `/api/telemetry`).
6. **Raw console command hygiene:**
   - Maintain strict character/length validation on `/api/raw` and clear `ELMLink.state` after raw commands in EV mode so changed CAN headers don't corrupt subsequent polls.

---

## 5. Conventions

- **Ruff config:** Defined in `pyproject.toml` (`line-length = 120`, `select = ["E", "F", "W", "I"]`, `ignore = ["E501", "E701", "E702"]`).
- **Adding a new EV profile:** Add `<make>_<model>.json` in `ev_profiles/` matching `_custom_template.json`, verify with `make build-backend`, and add a FakeELM decoding test in `tests/test_ev_service.py` when adding non-trivial multi-frame or bitfield formulas.
- **UI / PWA changes:** Keep XSS escaping (`esc()`) on all dynamic data rendered into HTML, bump `CACHE_NAME` in `static/sw.js` when changing cached shell assets, and verify with `make build-frontend` and `make e2e`.
