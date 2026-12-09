"""Playwright E2E tests for both Gas/Hybrid (ICE) and Electric (EV) dashboards."""
from __future__ import annotations

import glob
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _chromium_executable() -> str | None:
    """Use Playwright's default browser if present, else fall back to any cached Chromium."""
    env = os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
    if env and Path(env).exists():
        return env
    matches = sorted(glob.glob(str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    return matches[-1] if matches else None


@pytest.fixture(scope="module")
def server_url():
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/status", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.2)
    else:
        proc.terminate()
        raise RuntimeError(f"E2E server failed to start: {proc.stderr.read().decode(errors='replace')}")
    try:
        yield url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture
def page():
    exe = _chromium_executable()
    with sync_playwright() as p:
        kwargs = {"executable_path": exe} if exe else {}
        browser = p.chromium.launch(**kwargs)
        pg = browser.new_page(viewport={"width": 1500, "height": 1100})
        errors: list[str] = []
        pg.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        pg.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        yield pg, errors
        browser.close()


def test_ice_simulator_e2e(server_url, page):
    pg, errors = page
    pg.goto(server_url)
    pg.wait_for_selector("#g_rpm")
    assert pg.input_value("#wifiHost") == "192.168.0.10"
    assert pg.input_value("#wifiPort") == "35000"
    pg.click(".toggle i")
    assert pg.is_checked("#simToggle")
    assert pg.is_disabled("#wifiHost")
    assert pg.is_disabled("#wifiPort")
    pg.click("#btnConnect")
    pg.wait_for_function("document.querySelector('#g_rpm .num').textContent !== '--'", timeout=8000)

    pg.click("#btnScan")
    pg.wait_for_selector("#storedList .dtc code", timeout=8000)
    assert set(pg.locator("#storedList code").all_text_contents()) == {"P0171", "P0300"}
    assert pg.locator("#pendingList code").all_text_contents() == ["P0174"]

    # Raw AT console
    pg.click("#drawerBar")
    pg.fill("#termInput", "ATRV")
    pg.press("#termInput", "Enter")
    pg.wait_for_function("document.querySelector('#term').innerText.includes('V')", timeout=5000)

    # Clear codes modal
    pg.click("#btnClear")
    pg.wait_for_selector("#mClear.show")
    pg.click("#btnClearConfirm")
    pg.wait_for_function("document.querySelector('#storedList').innerText.includes('cleared')", timeout=5000)

    pg.click("#btnDisconnect")
    assert not errors, errors


def test_ev_simulator_e2e(server_url, page):
    pg, errors = page
    pg.goto(server_url)
    pg.wait_for_selector("#evProfile option", state="attached", timeout=8000)
    pg.click("#vtypeSeg button[data-vt='ev']")
    pg.wait_for_selector("#g_soc")
    pg.select_option("#evProfile", "hyundai_kia_64kwh")
    pg.click(".toggle i")
    pg.click("#btnConnect")
    pg.wait_for_function("document.querySelector('#g_soc .num').textContent !== '--'", timeout=8000)

    pg.click("#btnScan")
    pg.wait_for_selector("#storedList .dtc code", timeout=8000)
    pg.wait_for_selector("#cellSvg rect", timeout=8000)
    assert pg.locator("#storedList code").all_text_contents() == ["P0A7F"]
    assert pg.locator("#pendingList code").all_text_contents() == ["P0AFA"]
    assert pg.locator("#cellSvg rect").count() == 98
    assert not pg.is_disabled("#btnExportTxt")
    assert not pg.is_disabled("#btnExportJson")

    pg.click("#btnDisconnect")
    assert not errors, errors


def test_pwa_manifest_and_service_worker_e2e(server_url, page):
    pg, errors = page
    pg.goto(server_url)
    manifest_href = pg.locator('link[rel="manifest"]').get_attribute("href")
    assert manifest_href == "/manifest.webmanifest"
    sw_ready = pg.evaluate(
        "async () => { const reg = await navigator.serviceWorker.ready; return reg.active ? reg.scope : ''; }"
    )
    assert sw_ready.startswith(server_url)
    assert not errors, errors


def test_testdata_controls_e2e(server_url, page):
    pg, errors = page
    pg.goto(server_url)
    pg.wait_for_selector("#tdScenario option[value='lean_vacuum_leak']", state="attached", timeout=8000)
    pg.click("#sourceSeg button[data-src='testdata']")
    pg.select_option("#tdScenario", "lean_vacuum_leak")
    pg.click("#btnTdLoad")
    pg.wait_for_selector("#storedList .dtc code", timeout=8000)
    assert "P0171" in pg.locator("#storedList code").all_text_contents()
    pg.wait_for_selector("#replayBox", state="visible", timeout=5000)
    assert pg.locator("#tdPos").text_content().startswith("row 1 /")

    # Step forward and verify play/pause toggle
    pg.click("#btnTdStep")
    pg.wait_for_function("document.querySelector('#tdPos').textContent.startsWith('row 2 /')", timeout=5000)
    pg.click("#btnTdPlay")
    pg.wait_for_function("document.querySelector('#btnTdPlay').textContent.includes('Playing')", timeout=5000)
    pg.click("#btnTdPause")
    pg.wait_for_function("document.querySelector('#btnTdPlay').textContent.trim() === '▶ Play'", timeout=5000)

    pg.click("#btnDisconnect")
    assert not errors, errors


def test_csv_upload_and_replay_e2e(server_url, page):
    pg, errors = page
    pg.goto(server_url)
    pg.click("#sourceSeg button[data-src='testdata']")
    pg.set_input_files(
        "#tdFile",
        {
            "name": "sample.csv",
            "mimeType": "text/csv",
            "buffer": b"Time (s),RPM,Coolant Temp (C),DTC\n0,850,88,P0171\n1,2100,90,P0171\n",
        },
    )
    pg.click("#btnTdUpload")
    pg.wait_for_selector("#storedList .dtc code", timeout=8000)
    assert pg.locator("#storedList code").all_text_contents() == ["P0171"]
    assert pg.locator("#tdPos").text_content().strip() == "row 1 / 2"

    pg.click("#btnTdStep")
    pg.wait_for_function("document.querySelector('#tdPos').textContent.trim() === 'row 2 / 2'", timeout=5000)

    pg.click("#btnDisconnect")
    assert not errors, errors


def test_vehicle_enrichment_e2e(server_url, page):
    pg, errors = page
    mock_payload = {
        "vin": {"year": "2014", "make": "HONDA", "model": "ACCORD", "engine": "2.4L 4-cyl", "valid": True},
        "recalls": [
            {
                "campaign": "24V123000",
                "component": "FUEL SYSTEM",
                "summary": "Test recall summary",
                "remedy": "Replace pump",
            }
        ],
        "recalls_count": 1,
        "complaints": {"total": 12, "top_components": [{"component": "ENGINE", "count": 7}]},
        "cached": True,
        "errors": [],
    }
    pg.route(
        "**/api/vehicle/enrichment*",
        lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(mock_payload)),
    )
    pg.goto(server_url)
    pg.fill("#vVin", "1HGCM82633A123456")
    pg.click("#btnNhtsa")
    pg.wait_for_selector("#nhtsaBox", state="visible", timeout=8000)
    assert "24V123000" in pg.locator("#nhtsaBox").inner_text()
    assert "1 recall(s)" in pg.locator("#nhtsaBadge").inner_text()
    assert not errors, errors
