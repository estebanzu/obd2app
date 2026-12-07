"""NHTSA vPIC / recalls / complaints tests (mocked, plus opt-in live check)."""
from __future__ import annotations

import os

import pytest

import data_fetcher
from data_fetcher import (
    decode_vin,
    enrich_vehicle,
    format_enrichment_for_prompt,
    get_complaints_result,
    get_recalls,
    get_recalls_result,
)


VPIC_PAYLOAD = {
    "Count": 141,
    "Message": "Results returned successfully.",
    "Results": [
        {"Variable": "Error Code", "Value": "0"},
        {"Variable": "Error Text", "Value": "0 - VIN decoded clean."},
        {"Variable": "Model Year", "Value": "2003"},
        {"Variable": "Make", "Value": "HONDA"},
        {"Variable": "Model", "Value": "Accord"},
        {"Variable": "Trim", "Value": "EX"},
        {"Variable": "Body Class", "Value": "Sedan/Saloon"},
        {"Variable": "Vehicle Type", "Value": "PASSENGER CAR"},
        {"Variable": "Plant Country", "Value": "UNITED STATES (USA)"},
        {"Variable": "Manufacturer Name", "Value": "AMERICAN HONDA MOTOR CO., INC."},
        {"Variable": "Displacement (L)", "Value": "2.4"},
        {"Variable": "Engine Cylinders", "Value": "4"},
        {"Variable": "Engine Model", "Value": "K24A4"},
        {"Variable": "Fuel Type - Primary", "Value": "Gasoline"},
        {"Variable": "Destination Market", "Value": None},
    ],
}

RECALLS_PAYLOAD = {
    "Count": 2,
    "results": [
        {
            "NHTSACampaignNumber": "03V-123",
            "Component": "ELECTRICAL SYSTEM:IGNITION",
            "Summary": "The ignition switch may overheat and cause a loss of power.",
            "Consequence": "An engine stall increases the risk of a crash.",
            "Remedy": "Dealers will replace the ignition switch free of charge.",
            "ReportReceivedDate": "15/07/2003",
            "Manufacturer": "Honda",
        },
        {
            "NHTSACampaignNumber": "04V-456",
            "Component": "FUEL SYSTEM, GASOLINE:DELIVERY",
            "Summary": "A fuel leak may develop at the delivery pipe.",
            "Consequence": "Fuel leakage in the presence of an ignition source may cause a fire.",
            "Remedy": "Dealers will inspect and replace the fuel pipe.",
            "ReportReceivedDate": "02/02/2004",
            "Manufacturer": "Honda",
        },
    ],
}

COMPLAINTS_PAYLOAD = {
    "count": 5,
    "results": [
        {"odiNumber": 1, "components": "ELECTRICAL SYSTEM", "summary": "Dash lights flicker",
         "dateComplaintFiled": "2004-01-02", "crash": False, "fire": False, "injuries": 0, "deaths": 0},
        {"odiNumber": 2, "components": "ELECTRICAL SYSTEM", "summary": "Car stalls at speed",
         "dateComplaintFiled": "2004-03-04", "crash": True, "fire": False, "injuries": 1, "deaths": 0},
        {"odiNumber": 3, "components": "ELECTRICAL SYSTEM", "summary": "No start",
         "dateComplaintFiled": "2003-12-01", "crash": False, "fire": False, "injuries": 0, "deaths": 0},
        {"odiNumber": 4, "components": "FUEL/PROPULSION SYSTEM", "summary": "Fuel smell",
         "dateComplaintFiled": "2004-02-10", "crash": False, "fire": True, "injuries": 0, "deaths": 0},
        {"odiNumber": 5, "components": "ELECTRICAL SYSTEM", "summary": "Battery drains",
         "dateComplaintFiled": "2003-11-05", "crash": False, "fire": False, "injuries": 0, "deaths": 0},
    ],
}


@pytest.fixture
def nhtsa(monkeypatch, tmp_path):
    calls = []

    def fake_http_json(url, timeout=15.0):
        calls.append(url)
        if "decodevin" in url:
            return VPIC_PAYLOAD
        if "recallsByVehicle" in url:
            return RECALLS_PAYLOAD
        if "complaintsByVehicle" in url:
            return COMPLAINTS_PAYLOAD
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(data_fetcher, "_http_json", fake_http_json)
    monkeypatch.setattr(data_fetcher, "CACHE_DIR", tmp_path / "cache")
    return {"calls": calls, "cache_dir": tmp_path / "cache"}


def test_decode_vin_maps_vpic_fields(nhtsa):
    decoded = decode_vin("1HGCM82633A004352", cache_dir=nhtsa["cache_dir"])
    assert decoded["vin"] == "1HGCM82633A004352"
    assert decoded["valid"] is True
    assert decoded["year"] == "2003"
    assert decoded["make"] == "HONDA"
    assert decoded["model"] == "Accord"
    assert decoded["trim"] == "EX"
    assert decoded["body_class"] == "Sedan/Saloon"
    assert decoded["displacement_l"] == pytest.approx(2.4)
    assert decoded["engine"] == "2.4L 4-cyl"
    assert decoded["error_code"] == "0"
    assert decoded["cached"] is False
    assert len(nhtsa["calls"]) == 1


def test_vin_cache_prevents_repeat_network_call(nhtsa):
    first = decode_vin("1HGCM82633A004352", cache_dir=nhtsa["cache_dir"])
    second = decode_vin("1HGCM82633A004352", cache_dir=nhtsa["cache_dir"])
    assert first["cached"] is False
    assert second["cached"] is True
    assert second["make"] == first["make"]
    assert len(nhtsa["calls"]) == 1


def test_offline_falls_back_to_stale_cache(nhtsa, monkeypatch):
    decode_vin("1HGCM82633A004352", cache_dir=nhtsa["cache_dir"])
    get_recalls_result("Honda", "Accord", "2003", cache_dir=nhtsa["cache_dir"])

    def offline(url, timeout=15.0):
        raise OSError("network unreachable")

    monkeypatch.setattr(data_fetcher, "_http_json", offline)
    decoded = decode_vin("1HGCM82633A004352", force=True, cache_dir=nhtsa["cache_dir"])
    assert decoded["make"] == "HONDA"
    assert decoded["cached"] is True
    assert decoded["stale"] is True
    assert "network unreachable" in decoded["error"]


def test_recalls_are_normalized(nhtsa):
    result = get_recalls_result("Honda", "Accord", "2003", cache_dir=nhtsa["cache_dir"])
    assert result["count"] == 2
    assert result["items"][0]["campaign"] == "03V-123"
    assert result["items"][0]["component"] == "ELECTRICAL SYSTEM:IGNITION"
    assert "ignition switch" in result["items"][0]["summary"]
    assert result["items"][1]["campaign"] == "04V-456"
    # list convenience wrapper
    recalls = get_recalls("Honda", "Accord", "2003", cache_dir=nhtsa["cache_dir"])
    assert recalls[0]["campaign"] == "03V-123"


def test_complaints_grouped_by_top_component(nhtsa):
    result = get_complaints_result("Honda", "Accord", "2003", cache_dir=nhtsa["cache_dir"])
    assert result["total"] == 5
    assert result["top_components"][0] == {"component": "ELECTRICAL SYSTEM", "count": 4}
    assert result["top_components"][1] == {"component": "FUEL/PROPULSION SYSTEM", "count": 1}
    assert len(result["samples"]) == 5
    assert result["samples"][0]["date"] == "2004-03-04"
    assert result["samples"][0]["crash"] is True
    assert result["samples"][0]["injuries"] == 1


def test_enrich_vehicle_combines_all_sources(nhtsa):
    result = enrich_vehicle(
        {"vin": "1HGCM82633A004352", "year": "", "make": "", "model": "", "mileage": "100000"},
        cache_dir=nhtsa["cache_dir"],
    )
    assert result["vehicle"]["year"] == "2003"
    assert result["vehicle"]["make"] == "HONDA"
    assert result["recalls_count"] == 2
    assert result["complaints_count"] == 5
    assert result["complaints"]["top_components"][0]["count"] == 4
    assert result["errors"] == []
    prompt = format_enrichment_for_prompt(result)
    assert "NHTSA Safety & Defect Context" in prompt
    assert "03V-123" in prompt
    assert "ELECTRICAL SYSTEM" in prompt
    assert "Cross-reference" in prompt


def test_enrich_without_ymm_returns_graceful_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(data_fetcher, "_http_json", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    result = enrich_vehicle({"year": "", "make": "", "model": "", "vin": ""}, cache_dir=tmp_path / "cache")
    assert result["recalls"] == []
    assert result["complaints"]["total"] == 0
    assert result["errors"]  # required fields reported, no exception


@pytest.mark.integration
@pytest.mark.skipif(os.getenv("RUN_INTEGRATION") != "1", reason="set RUN_INTEGRATION=1 for live NHTSA calls")
def test_live_nhtsa_vin_decode():
    decoded = decode_vin("1HGCM82633A004352", force=True, timeout=20.0)
    assert decoded["make"] == "HONDA"
    assert decoded["year"] == "2003"
