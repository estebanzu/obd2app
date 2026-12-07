"""
Optional AI diagnostic quality evaluation.

Run only with a real Gemini key and the explicit marker::

    GEMINI_API_KEY=... pytest -m llm_eval -s

Each built-in scenario is fed to ``gemini-2.5-flash`` and the report must
contain at least one root-cause keyword for that fault.  This is intentionally
excluded from the normal unit/API test run (``-m "not llm_eval"``).
"""
from __future__ import annotations

import os

import pytest

from ai_service import ai
from replay_service import ReplayController

pytestmark = pytest.mark.llm_eval

SCENARIOS = {
    "lean_vacuum_leak": {
        "row": 5,
        "keywords": ["vacuum", "intake", "unmetered", "lean"],
    },
    "failing_alternator_voltage": {
        "row": -1,
        "keywords": ["alternator", "charging", "voltage", "battery"],
    },
    "stuck_open_thermostat": {
        "row": -1,
        "keywords": ["thermostat", "coolant temperature", "stuck open", "regulating"],
    },
    "bad_maf_sensor": {
        "row": 5,
        "keywords": ["maf", "mass air", "mass airflow", "sensor"],
    },
    "healthy_baseline": {
        "row": 5,
        "keywords": ["healthy", "normal", "no fault", "no dtc", "within specification"],
    },
}


@pytest.mark.skipif(not ai.api_key(), reason="GEMINI_API_KEY is not set")
@pytest.mark.parametrize("scenario_id,spec", SCENARIOS.items())
def test_ai_identifies_scenario_root_cause(scenario_id, spec):
    ctrl = ReplayController()
    ctrl.load_scenario(scenario_id)
    ctrl.seek(spec["row"])
    snapshot = ctrl.snapshot()
    report = ai.diagnose(ctrl.vehicle, ctrl.symptoms, snapshot)
    lower = report.lower()
    matches = [kw for kw in spec["keywords"] if kw.lower() in lower]
    assert matches, (
        f"Gemini did not mention any expected root-cause keyword {spec['keywords']} "
        f"for {scenario_id}. First 800 chars:\n{report[:800]}"
    )
