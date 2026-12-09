.DEFAULT_GOAL := help

VENV       := .venv
PY         := $(VENV)/bin/python
UV         := $(shell command -v uv 2>/dev/null)
NODE       := $(shell command -v node 2>/dev/null)
HOST       ?= 127.0.0.1
PORT       ?= 8000
PY_SOURCES := app.py obd_service.py ev_service.py ai_service.py data_fetcher.py replay_service.py obd_parser.py obd2_find_device.py

.PHONY: help setup install build build-backend build-frontend start dev stop restart \
        lint test e2e security sanity ci hooks validate check clean

help: ## Show available Makefile targets
	@echo "OBD2 AI Diagnostic - Available targets:"
	@echo ""
	@grep -E '^[a-zA-Z0-9_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

setup: $(PY) ## Create .venv and install runtime + dev dependencies
	@if [ -n "$(UV)" ]; then \
		$(UV) pip install -q --python $(PY) -r requirements.txt -r requirements-dev.txt; \
	else \
		$(PY) -m pip install -q --upgrade pip && \
		$(PY) -m pip install -q -r requirements.txt -r requirements-dev.txt; \
	fi
	@echo "[setup] Dependencies installed in $(VENV)"

install: setup ## Alias for setup

$(PY):
	@if [ -n "$(UV)" ]; then \
		$(UV) venv $(VENV) -q; \
	else \
		python3 -m venv $(VENV); \
	fi

build: build-backend build-frontend ## Build and verify both backend and frontend
	@echo "[build] Backend and frontend build checks passed."

build-backend: $(PY) ## Compile Python modules, verify imports, and validate EV JSON profiles
	@echo "[build-backend] Compiling Python sources..."
	@$(PY) -m py_compile $(PY_SOURCES)
	@echo "[build-backend] Verifying FastAPI app import..."
	@$(PY) -W error::DeprecationWarning -c "import app; assert app.app is not None"
	@echo "[build-backend] Validating EV profiles in ev_profiles/..."
	@$(PY) -c "import ev_service as e; ps = e.load_profiles(); errs = {k: p['error'] for k, p in ps.items() if 'error' in p}; assert ps and not errs, f'Invalid profiles: {errs}'; print(f'  OK: {len(ps)} EV profiles validated')"

build-frontend: $(PY) ## Validate static/index.html, PWA manifest/SW, and embedded JS syntax
	@echo "[build-frontend] Checking static/index.html & PWA assets..."
	@test -s static/index.html
	@test -s static/manifest.webmanifest
	@test -s static/sw.js
	@$(PY) -c "import json, pathlib, re; \
		m = json.loads(pathlib.Path('static/manifest.webmanifest').read_text(encoding='utf-8')); \
		assert m.get('name') and m.get('start_url') == '/' and m.get('display') == 'standalone' and m.get('icons'), 'Invalid manifest.webmanifest'; \
		html = pathlib.Path('static/index.html').read_text(encoding='utf-8'); \
		s = re.search(r'<script>(.*)</script>', html, re.S); assert s, 'No <script> block found'; \
		pathlib.Path('/tmp/obd2_frontend_check.js').write_text(s.group(1), encoding='utf-8')"
	@if [ -n "$(NODE)" ]; then \
		$(NODE) --check /tmp/obd2_frontend_check.js && $(NODE) --check static/sw.js && echo "  OK: embedded JS + sw.js syntax valid (node --check)"; \
	else \
		echo "  WARN: node not found; skipped JS syntax check"; \
	fi
	@rm -f /tmp/obd2_frontend_check.js

start: $(PY) ## Start backend + frontend server (http://$(HOST):$(PORT))
	@echo "[start] Serving OBD2 AI Diagnostic (backend + frontend) at http://$(HOST):$(PORT)"
	@$(PY) -m uvicorn app:app --host $(HOST) --port $(PORT)

dev: $(PY) ## Start backend + frontend with auto-reload for development
	@echo "[dev] Serving with auto-reload at http://$(HOST):$(PORT)"
	@$(PY) -m uvicorn app:app --host $(HOST) --port $(PORT) --reload

stop: ## Stop any running OBD2 server instances on port $(PORT)
	@echo "[stop] Stopping existing OBD2 server instances (port $(PORT))..."
	@PIDS=$$({ lsof -tiTCP:$(PORT) -sTCP:LISTEN 2>/dev/null; pgrep -f "uvicorn app:app" 2>/dev/null; } | sort -u); \
	if [ -n "$$PIDS" ]; then \
		kill $$PIDS 2>/dev/null || true; \
		sleep 0.5; \
		STILL=$$({ lsof -tiTCP:$(PORT) -sTCP:LISTEN 2>/dev/null; pgrep -f "uvicorn app:app" 2>/dev/null; } | sort -u); \
		if [ -n "$$STILL" ]; then \
			kill -9 $$STILL 2>/dev/null || true; \
		fi; \
		echo "[stop] Stopped PID(s): $$PIDS"; \
	else \
		echo "[stop] No running instances found."; \
	fi

restart: stop start ## Kill any running OBD2 server instances and start fresh

lint: $(PY) build-frontend ## Run ruff linter on Python sources and tests
	@echo "[lint] Running ruff..."
	@$(VENV)/bin/ruff check $(PY_SOURCES) tests/
	@echo "[lint] Passed."

test: $(PY) ## Run unit and API integration tests (pytest)
	@echo "[test] Running unit & API tests..."
	@PYTHONPATH=. $(PY) -m pytest -v tests/ --ignore=tests/e2e

e2e: $(PY) ## Run Playwright end-to-end browser tests (ICE + EV)
	@echo "[e2e] Running Playwright E2E tests..."
	@PYTHONPATH=. $(PY) -m pytest -v tests/e2e

security: $(PY) ## Run SAST (bandit), dependency audit (pip-audit), and secret hygiene checks
	@echo "[security] 1/3 Static analysis (bandit)..."
	@$(VENV)/bin/bandit -q -r $(PY_SOURCES) -ll
	@echo "[security] 2/3 Dependency vulnerability audit (pip-audit)..."
	@if [ -n "$(UV)" ]; then \
		$(UV) pip freeze --python $(PY) > /tmp/obd2_audit_reqs.txt && \
		$(VENV)/bin/pip-audit -r /tmp/obd2_audit_reqs.txt --no-deps --disable-pip --progress-spinner off || (rm -f /tmp/obd2_audit_reqs.txt; exit 1); \
		rm -f /tmp/obd2_audit_reqs.txt; \
	else \
		$(VENV)/bin/pip-audit --progress-spinner off; \
	fi
	@echo "[security] 3/3 Secret & unsafe-eval hygiene check..."
	@$(PY) -c "import pathlib, re; \
		gi = pathlib.Path('.gitignore').read_text(); assert '.env' in gi, '.env not in .gitignore'; \
		bad = []; \
		[bad.append(f) for f in ['app.py','obd_service.py','ev_service.py','ai_service.py','data_fetcher.py','replay_service.py','obd_parser.py','static/index.html','static/sw.js'] \
		 if re.search(r'AIza[0-9A-Za-z_-]{30,}', pathlib.Path(f).read_text(encoding='utf-8'))]; \
		assert not bad, f'Hardcoded Google API key found in: {bad}'; \
		ev_src = pathlib.Path('ev_service.py').read_text(encoding='utf-8'); \
		assert not re.search(r'\b(eval|exec)\s*\(', ev_src), 'Unsafe eval/exec found in ev_service.py'; \
		print('  OK: no hardcoded keys, .env ignored, no eval/exec')"
	@echo "[security] All security checks passed."

sanity: build lint test ## Fast sanity gate (build, lint, unit & API tests)
	@echo "[sanity] Sanity checks passed!"

ci: validate ## Full read-only CI pipeline (build, lint, test, security, e2e)

hooks: ## Install tracked Git pre-commit hook (.githooks/pre-commit -> make sanity)
	@chmod +x .githooks/pre-commit
	@git config core.hooksPath .githooks
	@echo "[hooks] Installed pre-commit hook (core.hooksPath=.githooks)"

validate: build lint test security e2e ## Run full validation suite (build, lint, test, security, e2e)
	@echo "[validate] All checks passed!"

check: validate ## Alias for validate

clean: ## Remove Python caches and temporary test artifacts
	@rm -rf __pycache__ tests/__pycache__ tests/e2e/__pycache__ .pytest_cache .ruff_cache /tmp/obd2_frontend_check.js /tmp/obd2_audit_reqs.txt
	@find . -maxdepth 3 -name "*.pyc" -delete
	@echo "[clean] Cleaned caches."
