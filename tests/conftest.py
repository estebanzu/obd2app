"""Shared pytest fixtures for the OBD2 diagnostic app."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as app_module  # noqa: E402
import ai_service  # noqa: E402
import data_fetcher  # noqa: E402
from obd_service import service  # noqa: E402


@pytest.fixture(autouse=True)
def clean_service():
    """Every test starts and ends disconnected, with no cached global scan."""
    service.disconnect()
    app_module.last_scan.clear()
    yield
    service.disconnect()
    app_module.last_scan.clear()
    ai_service.ai.reset()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """FastAPI TestClient with sessions.json redirected into tmp_path."""
    monkeypatch.setattr(app_module.store, "path", tmp_path / "sessions.json")
    with TestClient(app_module.app) as test_client:
        yield test_client


@pytest.fixture
def scenarios_dir() -> Path:
    return data_fetcher.SCENARIOS_DIR
