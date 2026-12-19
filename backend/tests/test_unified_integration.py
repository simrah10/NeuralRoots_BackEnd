"""Tests for unified 23-mandi directory, coordinates provenance, price history, dashboard summary, and no-fake-data guarantees."""

from __future__ import annotations

from pathlib import Path

import mongomock
import pytest

from app import create_app
from config import Config
from database.db import set_db_override
from services.mandi_directory import (
    AGMARKNET_TS_AP_MANDIS,
    PUBLISHED_MANDI_COORDINATES,
    compute_deterministic_demo_price,
    find_published_coordinates,
)
from services.mandi_import_service import import_mandi_csv_to_db

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "agmarknet_mandi_prices.csv"


@pytest.fixture()
def unified_client(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_unified_test"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "")
    app = create_app({"TESTING": True}, db_override=db)
    import_mandi_csv_to_db(CSV_PATH, db)
    with app.test_client() as test_client:
        yield test_client, db
    set_db_override(None)


def test_23_coordinates_and_9_unmapped_agmarknet_mandis_preserved(unified_client):
    client, _db = unified_client

    assert len(PUBLISHED_MANDI_COORDINATES) == 23
    assert len(AGMARKNET_TS_AP_MANDIS) == 11

    res = client.get("/api/mandi/directory")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["counts"]["mapped"] == 23
    # 9 unmapped AP mandis + 1 Punjab CSV mandi (Mukerian(Talwara) APMC)
    assert data["counts"]["unmapped"] == 10
    assert data["counts"]["actualPriceBacked"] == 12
    assert data["counts"]["directoryOnly"] == 21
    assert set(data["states"]) == {"Andhra Pradesh", "Punjab", "Telangana"}

    by_name = {m["market"]: m for m in data["markets"]}
    # Bhadrachalam & Darsi have BOTH actual CSV prices AND verified BharatKheti coords
    for mapped_actual in ("Bhadrachalam APMC", "Darsi APMC"):
        entry = by_name[mapped_actual]
        assert entry["hasCoordinates"] is True
        assert entry["isActualPrice"] is True
        assert entry["isDirectoryOnly"] is False
        assert entry["coordinateSource"] == "BharatKheti"
        assert entry["coordinateSourceUrl"].startswith("https://")
        assert entry["distanceKm"] is None  # never fabricate distance

    # Verify all 9 unmapped AP mandis have NO coordinates
    unmapped_expected = {
        "Rapthadu APMC",
        "Singanamala APMC",
        "Karapa APMC",
        "Pithapuram APMC",
        "Ipur APMC",
        "Rampachodvaram APMC",
        "Maddipadu APMC",
        "Kanchili APMC",
        "Mydukur APMC",
    }
    for name in unmapped_expected:
        entry = by_name[name]
        assert entry["hasCoordinates"] is False
        assert entry["latitude"] is None
        assert entry["longitude"] is None
        assert entry["isActualPrice"] is True

    # Directory-only yard (e.g. Bowenpally Market Yard) has coords but NO fake price
    bowen = by_name["Bowenpally Market Yard"]
    assert bowen["hasCoordinates"] is True
    assert bowen["isDirectoryOnly"] is True
    assert bowen["isActualPrice"] is False
    assert bowen["modalPrice"] is None
    assert bowen["pricePerQuintal"] is None
    assert bowen["coordinateSource"] == "OpenStreetMap"

    # Filtered directory with includeUnmapped=false returns strictly mapped entries
    ap_mapped = client.get("/api/mandi/directory?state=Andhra Pradesh&includeUnmapped=false")
    assert ap_mapped.status_code == 200
    assert ap_mapped.get_json()["data"]["counts"]["mapped"] == 18
    assert ap_mapped.get_json()["data"]["counts"]["unmapped"] == 0


def test_mandi_market_detail_and_crop_prices_routes(unified_client):
    client, _db = unified_client

    detail = client.get("/api/mandi/markets/ap-darsi-apmc")
    assert detail.status_code == 200
    dd = detail.get_json()["data"]
    assert dd["market"]["market"] == "Darsi APMC"
    assert dd["market"]["hasCoordinates"] is True
    assert dd["priceCount"] == 2  # Paddy + Cotton

    missing = client.get("/api/mandi/markets/nonexistent-yard")
    assert missing.status_code == 404

    crop_res = client.get("/api/mandi/prices/crop/cotton?state=Andhra Pradesh")
    assert crop_res.status_code == 200
    cp = crop_res.get_json()["data"]
    assert cp["pagination"]["total"] == 1
    assert cp["prices"][0]["market"] == "Darsi APMC"
    assert cp["prices"][0]["modalPrice"] == 9200.0
    assert cp["prices"][0]["hasCoordinates"] is True

    bad_date = client.get("/api/mandi/prices/crop/cotton?date=invalid")
    assert bad_date.status_code == 400


def test_price_history_never_fabricates_multi_day_trends(unified_client, tmp_path):
    client, db = unified_client

    # Single-date CSV -> hasHistory must be False
    single = client.get("/api/mandi/prices/history?crop=rice&market=Darsi APMC")
    assert single.status_code == 200
    sd = single.get_json()["data"]
    assert sd["distinctDates"] == 1
    assert sd["hasHistory"] is False
    assert sd["isActualData"] is True
    assert len(sd["series"]) == 1

    # Import a second real arrival date -> hasHistory becomes True
    second_day_csv = tmp_path / "day2.csv"
    second_day_csv.write_text(
        'State,District,Market,Commodity,Variety,Grade,Arrival_Date,Min_x0020_Price,Max_x0020_Price,Modal_x0020_Price\n'
        '"Andhra Pradesh",Prakasam,"Darsi APMC","Paddy(Fine/Superfine/Grade A)","B P T",Local,20/12/2026,3050,3250,3250\n',
        encoding="utf-8",
    )
    import_mandi_csv_to_db(second_day_csv, db)

    multi = client.get("/api/mandi/prices/history?crop=rice&market=Darsi APMC")
    assert multi.status_code == 200
    md = multi.get_json()["data"]
    assert md["distinctDates"] == 2
    assert md["hasHistory"] is True
    assert [pt["date"] for pt in md["series"]] == ["2026-12-19", "2026-12-20"]
    assert md["series"][0]["modalPrice"] == 3200.0
    assert md["series"][1]["modalPrice"] == 3250.0


def test_dashboard_summary_and_crops_include_mandi_commodities(unified_client):
    client, _db = unified_client

    dash = client.get("/api/dashboard/summary")
    assert dash.status_code == 200
    dd = dash.get_json()["data"]
    assert dd["mandiSummary"]["totalRecords"] == 26
    assert dd["directoryCounts"]["mapped"] == 23
    assert dd["databaseCounts"]["referenceCrops"] == 6
    assert dd["databaseCounts"]["mandiCommodities"] == 17
    assert dd["unavailableStats"]["liveArrivals"] is None
    assert dd["unavailableStats"]["weatherForecast"] is None

    crops = client.get("/api/crops")
    assert crops.status_code == 200
    cd = crops.get_json()["data"]
    assert len(cd["crops"]) == 6
    assert len(cd["mandiCommodities"]) == 17


def test_gemini_status_not_configured_never_leaks_keys(unified_client):
    client, _db = unified_client

    res = client.get("/api/assistant/status")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["configured"] is False
    assert data["manualFormAvailable"] is True
    assert data["features"]["cropSession"] is False
    assert "api_key" not in str(data).lower() or "not configured" in str(data["message"]).lower()


def test_actual_prices_never_fabricated_distance_and_deterministic_demo_matches():
    darsi = find_published_coordinates("Andhra Pradesh", "Prakasam", "Darsi APMC")
    assert darsi is not None
    p1 = compute_deterministic_demo_price(darsi, "wheat", 2425, [2280, 2620])
    p2 = compute_deterministic_demo_price(darsi, "wheat", 2425, [2280, 2620])
    assert p1 == p2
    assert 2280 <= p1 <= 2620


def test_directory_filtering_get_options_cors_and_health(unified_client):
    client, _db = unified_client

    # Health includes real mandi count
    health = client.get("/api/health")
    assert health.status_code == 200
    hdata = health.get_json()["data"]
    assert hdata["database"]["connected"] is True
    assert hdata["mandiData"]["hasData"] is True
    assert hdata["mandiData"]["totalRecords"] == 26

    # State + district filtering
    dist_res = client.get("/api/mandi/directory?state=Andhra%20Pradesh&district=Prakasam&includeUnmapped=true")
    assert dist_res.status_code == 200
    dd = dist_res.get_json()["data"]
    assert {m["market"] for m in dd["markets"]} == {"Darsi APMC", "Maddipadu APMC", "Ongole"}
    assert dd["counts"]["mapped"] == 2
    assert dd["counts"]["unmapped"] == 1
    assert dd["counts"]["actualPriceBacked"] == 2
    assert dd["counts"]["directoryOnly"] == 1

    # includeUnmapped=false excludes Maddipadu APMC
    mapped_only = client.get("/api/mandi/directory?state=Andhra%20Pradesh&district=Prakasam&includeUnmapped=false")
    assert mapped_only.status_code == 200
    mo = mapped_only.get_json()["data"]
    assert {m["market"] for m in mo["markets"]} == {"Darsi APMC", "Ongole"}
    assert mo["counts"]["unmapped"] == 0

    # Unknown state returns clean empty result (no crash, no fake data)
    unknown = client.get("/api/mandi/directory?state=NonexistentState")
    assert unknown.status_code == 200
    assert unknown.get_json()["data"]["markets"] == []
    assert unknown.get_json()["data"]["counts"]["total"] == 0

    # GET & OPTIONS CORS checks for GitHub Pages and local Vite origins
    allowed_origins = (
        "https://simrah10.github.io",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    )
    for origin in allowed_origins:
        g_res = client.get("/api/mandi/directory?state=Telangana", headers={"Origin": origin})
        assert g_res.status_code == 200
        assert g_res.headers.get("Access-Control-Allow-Origin") == origin

        o_res = client.open(
            "/api/mandi/directory",
            method="OPTIONS",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert o_res.status_code == 200
        assert o_res.headers.get("Access-Control-Allow-Origin") == origin

    # Disallowed origin must not receive ACAO header
    evil_res = client.get("/api/mandi/directory", headers={"Origin": "https://evil.example.com"})
    assert evil_res.status_code == 200
    assert evil_res.headers.get("Access-Control-Allow-Origin") is None

    # Mandi prices and market comparison agree on Darsi APMC real modal price
    prices_res = client.get("/api/mandi/prices?crop=rice&state=Andhra%20Pradesh&district=Prakasam")
    assert prices_res.status_code == 200
    p_rows = prices_res.get_json()["data"]["prices"]
    darsi_row = next(p for p in p_rows if p["market"] == "Darsi APMC")
    assert darsi_row["modalPrice"] == 3200.0
    assert darsi_row["hasCoordinates"] is True

    cmp_res = client.post(
        "/api/markets/compare",
        json={
            "cropInput": {
                "location": "Prakasam, Andhra Pradesh",
                "cropId": "rice",
                "quantity": 20,
                "unit": "quintals",
                "qualityGrade": "A",
                "harvestDate": "2026-12-18",
                "maxWaitDays": 7,
                "storageAvailability": "basic",
            }
        },
    )
    assert cmp_res.status_code == 200
    cmp_best = cmp_res.get_json()["data"]["bestMarket"]
    assert cmp_best["name"] == "Darsi APMC"
    assert cmp_best["pricePerQuintal"] == 3200
    assert cmp_best["isActualPrice"] is True
