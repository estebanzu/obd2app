"""Unit tests for ELM327 hex decoding and flexible OBD-II CSV normalization."""
from __future__ import annotations

import math

import pytest

from data_fetcher import (
    parse_number,
    parse_obd_csv,
    row_to_pids,
    rows_to_snapshot,
)
from obd_parser import decode_dtc_hex, decode_pid_hex, parse_elm_response


# ---------------------------------------------------------------------------
# ELM327 / hex PID decoding
# ---------------------------------------------------------------------------
def test_decode_rpm_with_can_frame_id():
    r = decode_pid_hex("7E8 04 41 0C 1A F8", "010C")
    assert r["ok"] is True
    assert r["key"] == "rpm"
    assert r["value"] == pytest.approx(1726.0)
    assert r["unit"] == "rpm"


def test_decode_coolant_and_fuel_trim():
    coolant = decode_pid_hex("41 05 82", "0105")
    assert coolant["value"] == pytest.approx(90.0)

    stft = decode_pid_hex("41 06 82", "0106")
    assert stft["value"] == pytest.approx((0x82 - 128) * 100 / 128, abs=0.01)

    ltft = decode_pid_hex("41 07 74", "0107")
    assert ltft["value"] == pytest.approx((0x74 - 128) * 100 / 128, abs=0.01)


def test_decode_maf_throttle_and_voltage():
    maf = decode_pid_hex("41 10 0A 2C", "0110")
    assert maf["value"] == pytest.approx((0x0A * 256 + 0x2C) / 100)

    throttle = decode_pid_hex("41 11 33", "0111")
    assert throttle["value"] == pytest.approx(0x33 * 100 / 255, rel=1e-4)

    voltage = decode_pid_hex("41 42 37 B8", "0142")
    assert voltage["value"] == pytest.approx(14.264)


def test_unsupported_pid_and_short_payload():
    assert decode_pid_hex("41 99 00", "0199")["ok"] is False
    short = decode_pid_hex("41 0C 1A", "010C")
    assert short["ok"] is False
    assert short["value"] is None


def test_decode_dtc_mode03_count_byte():
    dtcs = decode_dtc_hex("7E8 06 43 02 01 71 03 00")
    assert dtcs == ["P0171", "P0300"]


def test_decode_dtc_text_fallback():
    assert decode_dtc_hex("43 01 74") == ["P0174"]


@pytest.mark.parametrize("text,status", [
    ("NO DATA", "no_data"),
    ("?", "unsupported_command"),
    ("UNABLE TO CONNECT", "unable_to_connect"),
    ("CAN ERROR", "can_error"),
    ("", "timeout"),
])
def test_elm_error_and_timeout_responses(text, status):
    parsed = parse_elm_response(text)
    assert parsed["ok"] is False
    assert parsed["status"] == status


def test_elm_searching_then_payload():
    parsed = parse_elm_response("SEARCHING...\n41 0C 1A F8")
    assert parsed["ok"] is True
    assert parsed["bytes"] == [0x0C, 0x1A, 0xF8]


# ---------------------------------------------------------------------------
# CSV normalization
# ---------------------------------------------------------------------------
GITHUB_N53_CSV = """time (ms.),fault_label,RPM [RPM],PEDAL INPUT [%],MAF [g/s],NOx [ppm]
0.0,airleak_nox,674.0032356524198,0.0,1.3437362814905605,176.25950019767018
500.0,airleak_nox,880.2090104469513,2.023329028172751,1.5685791829960958,219.54504493932535
1000.0,airleak_nox,912.5,3.1,1.72,240.0
"""

TORQUE_CSV = """Device Time,Engine RPM(rpm),Engine Coolant Temperature(°C),Short Term Fuel Trim Bank 1(%),Long Term Fuel Trim Bank 1(%),Mass Air Flow(g/s),Intake Manifold Pressure(kPa),Throttle Position(%),ELM Voltage(V),Vehicle Speed(km/h),DTC
00:00:01.0,812,89,18.5,21.2,2.05,34,3.2,14.1 V,0,
00:00:02.0,796,89,19.0,21.4,2.01,33.8,3.1,14.2 V,0,
"""


def test_parse_github_n53_columns_and_units():
    parsed = parse_obd_csv(GITHUB_N53_CSV, filename="n53_airleak_MAF_NOx.csv")
    assert parsed["row_count"] == 3
    assert parsed["filename"] == "n53_airleak_MAF_NOx.csv"
    assert parsed["pid_columns"]["rpm"] == "RPM [RPM]"
    # Pedal input is normalized onto the throttle PID.
    assert parsed["pid_columns"]["throttle"] == "PEDAL INPUT [%]"
    assert parsed["pid_columns"]["maf"] == "MAF [g/s]"
    assert parsed["pid_columns"]["nox"] == "NOx [ppm]"
    assert parsed["rows"][1]["t"] == pytest.approx(0.5)  # milliseconds -> seconds
    assert parsed["rows"][1]["rpm"] == pytest.approx(880.2090104469513)
    assert parsed["rows"][1]["throttle"] == pytest.approx(2.023329028172751)
    assert parsed["rows"][1]["nox"] == pytest.approx(219.54504493932535)
    # Missing identifiers are reported rather than silently invented.
    assert "coolant_temp" in parsed["missing_pids"]
    assert "voltage" in parsed["missing_pids"]


def test_parse_torque_pro_aliases_and_units():
    parsed = parse_obd_csv(TORQUE_CSV, filename="torque.csv")
    assert parsed["row_count"] == 2
    row = parsed["rows"][0]
    assert row["rpm"] == pytest.approx(812)
    assert row["coolant_temp"] == pytest.approx(89)
    assert row["stft_b1"] == pytest.approx(18.5)
    assert row["ltft_b1"] == pytest.approx(21.2)
    assert row["maf"] == pytest.approx(2.05)
    assert row["map"] == pytest.approx(34)
    assert row["throttle"] == pytest.approx(3.2)
    assert row["voltage"] == pytest.approx(14.1)
    assert row["speed"] == pytest.approx(0)
    assert row["t"] == pytest.approx(1.0)


def test_missing_and_nan_sensor_columns_are_none():
    csv_text = """TIME,RPM,COOLANT_TEMP,SHORT_FUEL_TRIM_1,LONG_FUEL_TRIM_1,MAF,INTAKE_PRESSURE,THROTTLE_POS,ELM_VOLTAGE
0,800,NaN,1.5,-2.0,,34,,14.1
1,810,,,N/A,2.3,35,4.0,14.2
"""
    parsed = parse_obd_csv(csv_text)
    assert parsed["row_count"] == 2
    first, second = parsed["rows"]
    assert first["rpm"] == 800
    assert first["coolant_temp"] is None
    assert first["maf"] is None
    assert first["throttle"] is None
    assert second["coolant_temp"] is None
    assert second["stft_b1"] is None
    assert second["ltft_b1"] is None
    # Every canonical key exists even when the source column is absent.
    for key in ("rpm", "coolant_temp", "stft_b1", "ltft_b1", "maf", "map", "throttle", "voltage"):
        assert key in first
    assert parsed["missing_pids"] == []


def test_row_with_only_empty_values_is_skipped():
    csv_text = """TIME,RPM,MAF
0,800,2.2
1,,
"""
    parsed = parse_obd_csv(csv_text)
    assert parsed["row_count"] == 1
    assert parsed["skipped_rows"] == 1


def test_parse_number_formats():
    assert parse_number("14.1 V") == pytest.approx(14.1)
    assert parse_number("1,234.5") == pytest.approx(1234.5)
    assert parse_number("14,2") == pytest.approx(14.2)
    assert parse_number("-3.5%") == pytest.approx(-3.5)
    assert parse_number("NaN") is None
    assert parse_number("") is None
    assert math.isnan(parse_number("nan") or math.nan)


def test_rows_to_snapshot_shape():
    parsed = parse_obd_csv(TORQUE_CSV)
    snap = rows_to_snapshot(parsed, index=1, source="csv")
    assert snap["source"] == "csv"
    assert snap["live_pids"]["rpm"]["value"] == pytest.approx(796)
    assert snap["live_pids"]["ltft_b1"]["unit"] == "%"
    assert snap["replay"]["row_index"] == 1
    assert snap["replay"]["row_count"] == 2
    assert snap["freeze_frame"]["data"]["DTC_RPM"]["value"] == pytest.approx(796)


def test_row_to_pids_ignores_none():
    pids, extras = row_to_pids({"rpm": 800, "maf": None, "speed": 12.0})
    assert set(pids) == {"rpm"}
    assert set(extras) == {"speed"}


def test_header_variants():
    from data_fetcher import normalize_header

    assert normalize_header("SHORT_FUEL_TRIM_1")[0] == "stft_b1"
    assert normalize_header("LONG_FUEL_TRIM_2")[0] == "ltft_b2"
    assert normalize_header("Intake Manifold Pressure(kPa)")[0] == "map"
    assert normalize_header("ELM_VOLTAGE")[0] == "voltage"
    assert normalize_header("PEDAL INPUT [%]")[0] == "throttle"
    assert normalize_header("NOx [ppm]")[0] == "nox"
    assert normalize_header("fault_label")[0] is None
