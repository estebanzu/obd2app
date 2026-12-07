# AGENTS.md — Guide for AI Coding Agents

This file tells AI coding agents how this repository is structured, how to verify changes, and which invariants must never be broken.

---

## 1. Project Overview

A locally hosted **AI-powered OBD-II & EV Diagnostic Desktop Web App** for Windows (and Linux/macOS dev):
- **Backend:** Python 3.10+, FastAPI, `uvicorn`, `pyserial`, `obd` (`python-OBD`), `google-genai`.
- **Frontend:** Single-file vanilla HTML/CSS/JS dashboard at `static/index.html` (no Node bundler or build step required at runtime).
- **Persistence:** Local JSON only (`sessions.json` for vehicle profiles & chat history; `.env` for `GEMINI_API_KEY` and `GEMINI_MODEL`). No external database.

---

## 2. File Map

| File | Responsibility |
| --- | --- |
| `app.py` | FastAPI routes, SSE `/api/telemetry`, atomic `sessions.json` store, `.env` settings endpoints |
| `obd_service.py` | Serial port discovery, `python-OBD` (`fast=False`) wrapper, ICE Simulator, raw AT console, delegation to `ev_service` |
| `ev_service.py` | Direct ELM327 `ELMLink`, ISO-TP frame reassembly, UDS `21`/`22`/`19`/`14`, passive CAN `ATMA`, safe AST formula evaluator, EV Simulator |
| `ai_service.py` | `google-genai` wrapper (`gemini-2.5-flash`), ICE (ASE Master Tech) & EV (ASE L3/xEV) prompts, stateless-per-call chat reconstruction |
| `static/index.html` | Dark-mode automotive UI, dynamic ICE/EV SVG gauges + min/max, HV cell bar chart, raw console drawer, markdown renderer, modals |
| `ev_profiles/*.json` | Declarative EV CAN/UDS decoders (files prefixed with `_` are templates and ignored at runtime) |
| `obd_parser.py`, `replay_service.py`, `data_fetcher.py` | Auxiliary pure OBD parser, scenario/CSV replay, and NHTSA/CSV helper modules |
| `tests/test_ev_service.py` | Unit + FakeELM ISO-TP/UDS/Tesla CAN protocol tests |
| `tests/test_api.py` | FastAPI `TestClient` integration tests (isolated `tmp_path` store & `.env`) |
| `tests/e2e/test_dashboard_e2e.py` | Playwright browser E2E tests for both ICE and EV simulator flows |
| `Makefile` | Canonical build, start, lint, test, e2e, security, and validation commands |
| `start.bat` | Windows one-click launcher (keep CRLF line endings!) |

---

## 3. Standard Commands

Always use the `Makefile` targets rather than ad-hoc commands:

```bash
make build       # Compile Python, check app import (deprecation warnings = errors), validate EV JSONs + JS syntax
make lint        # ruff check + frontend JS check
make test        # Unit & FastAPI integration tests (pytest)
make e2e         # Playwright E2E browser tests (spins up an ephemeral server on a free port)
make security    # bandit (SAST) + pip-audit (CVEs) + secret & eval/exec hygiene checks
make validate    # Full gate: build -> lint -> test -> security -> e2e
```

**Rule:** Before declaring any code change complete, run `make validate` and confirm all checks pass with zero errors.

---

## 4. Non-Negotiable Invariants

1. **Never crash the server on flaky ELM327 hardware:**
   - Always connect `python-OBD` with `fast=False` and explicit timeouts.
   - Catch serial/OBD exceptions per-command and return structured JSON errors/warnings rather than unhandled 500s.
   - Always release the serial port on disconnect and FastAPI lifespan shutdown.
2. **Safe formula evaluation only:**
   - Never introduce `eval()`, `exec()`, or `compile()` in `ev_service.py` or anywhere else. All EV profile formulas must go through the AST whitelist in `ev_service.eval_formula()`.
3. **Never commit secrets or user data:**
   - `.env`, `sessions.json`, `.venv/`, and caches must remain in `.gitignore`.
   - Tests must always monkeypatch `app.store` and `app.ENV_PATH` to `tmp_path` so running tests never mutates local user state.
4. **High-Voltage (EV) AI safety:**
   - Keep the HV safety guardrails in `ai_service.py` intact: never instruct untrained owners to open HV packs, unplug orange cables, or probe HV circuits.
5. **Windows compatibility:**
   - Keep `start.bat` with CRLF (`\r\n`) line endings and standard Windows `venv` + `pip` (do not require `uv` in `start.bat`).
   - Keep `static/index.html` zero-build (vanilla JS/CSS, no external CDN dependencies required for core UI rendering).
6. **Raw console command hygiene:**
   - Maintain strict character/length validation on `/api/raw` and clear `ELMLink.state` after raw commands in EV mode so changed CAN headers don't corrupt subsequent polls.

---

## 5. Conventions

- **Ruff config:** Defined in `pyproject.toml` (`line-length = 120`, `select = ["E", "F", "W", "I"]`).
- **Adding a new EV profile:** Add `<make>_<model>.json` in `ev_profiles/` matching `_custom_template.json`, verify with `make build-backend`, and add a FakeELM decoding test in `tests/test_ev_service.py` when adding non-trivial multi-frame or bitfield formulas.
- **UI changes:** Keep XSS escaping (`esc()`) on all dynamic data rendered into HTML, and verify with `make build-frontend` and `make e2e`.
