"""Tests for AGMARKNET CSV import, duplicate prevention, mandi APIs, and market comparison integration."""

from __future__ import annotations

import hashlib
from pathlib import Path

import mongomock
import pytest
from pymongo.errors import DuplicateKeyError

from app import create_app
from config import Config
from database.db import set_db_override
from services.mandi_import_service import COLLECTION_NAME, import_mandi_csv_to_db, parse_mandi_csv
from services.mandi_service import build_freshness_info

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "agmarknet_mandi_prices.csv"


@pytest.fixture()
def mandi_client(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_mandi_test"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "")
    app = create_app({"TESTING": True}, db_override=db)
    summary = import_mandi_csv_to_db(CSV_PATH, db)
    with app.test_client() as test_client:
        yield test_client, db, summary
    set_db_override(None)


def test_actual_csv_import_and_original_file_preserved(mandi_client):
    _client, db, summary = mandi_client

    assert CSV_PATH.exists()
    assert summary["detectedHeaders"] == [
        "State",
        "District",
        "Market",
        "Commodity",
        "Variety",
        "Grade",
        "Arrival_Date",
        "Min_x0020_Price",
        "Max_x0020_Price",
        "Modal_x0020_Price",
    ]
    assert summary["totalRows"] == 26
    assert summary["validUniqueRows"] == 26
    assert summary["inserted"] == 26
    assert summary["updated"] == 0
    assert summary["unchanged"] == 0
    assert summary["invalidCount"] == 0
    assert summary["duplicateInFileCount"] == 0
    assert summary["totalInCollection"] == 26
    assert db[COLLECTION_NAME].count_documents({}) == 26

    # Raddish typo flagged and normalized while preserving original commodity string
    radish_doc = db[COLLECTION_NAME].find_one({"commodity": "Raddish"})
    assert radish_doc is not None
    assert radish_doc["commodityNormalized"] == "Radish"
    assert radish_doc["cropId"] == "radish"
    assert any("Raddish->Radish" in w for w in radish_doc["dataWarnings"])

    # Ground Nut Seed kept distinct from Groundnut
    gn_seed = db[COLLECTION_NAME].find_one({"commodity": "Ground Nut Seed"})
    gn_plain = db[COLLECTION_NAME].find_one({"commodity": "Groundnut"})
    assert gn_seed["cropId"] == "groundnut-seed"
    assert gn_seed["modalPrice"] == 14000.0
    assert gn_plain["cropId"] == "groundnut"
    assert gn_plain["modalPrice"] == 9000.0


def test_idempotent_reimport_and_compound_unique_index(mandi_client, tmp_path):
    _client, db, _first_summary = mandi_client

    original_hash = hashlib.sha256(CSV_PATH.read_bytes()).hexdigest()
    second_summary = import_mandi_csv_to_db(CSV_PATH, db)
    assert second_summary["inserted"] == 0
    assert second_summary["updated"] == 0
    assert second_summary["unchanged"] == 26
    assert second_summary["totalInCollection"] == 26
    assert hashlib.sha256(CSV_PATH.read_bytes()).hexdigest() == original_hash

    # Verify MongoDB enforces the compound unique index directly
    existing = db[COLLECTION_NAME].find_one({"market": "Maddipadu APMC", "commodity": "Bengal Gram(Gram)(Whole)"})
    dup_doc = {k: v for k, v in existing.items() if k != "_id"}
    dup_doc["recordKey"] = "different-hash-to-test-compound-index"
    with pytest.raises(DuplicateKeyError):
        db[COLLECTION_NAME].insert_one(dup_doc)

    # Updating a single record's modal price updates only that 1 record
    updated_csv = tmp_path / "updated.csv"
    text = CSV_PATH.read_text(encoding="utf-8").replace(
        "Gulabi,FAQ,19/12/2026,5920,5920,5920",
        "Gulabi,FAQ,19/12/2026,5920,6100,6020",
    )
    updated_csv.write_text(text, encoding="utf-8")
    third_summary = import_mandi_csv_to_db(updated_csv, db)
    assert third_summary["inserted"] == 0
    assert third_summary["updated"] == 1
    assert third_summary["unchanged"] == 25
    assert third_summary["totalInCollection"] == 26


def test_dirty_csv_dates_missing_values_prices_and_duplicates(tmp_path):
    dirty = tmp_path / "dirty_agmarknet.csv"
    dirty.write_text(
        "\ufeffState,District,Market,Commodity,Variety,Grade,Arrival_Date,Min_x0020_Price,Max_x0020_Price,Modal_x0020_Price,Arrivals (Tonnes)\n"
        'Maharashtra,Nashik,Lasalgaon APMC,Onion,Red,FAQ,18/12/2026,"₹2,100","Rs. 2,500","2,350",12.5\n'
        'Maharashtra,Nashik,Lasalgaon APMC,Onion,Red,FAQ,18/12/2026,"2,100","2,500","2,350",12.5\n'
        "Punjab,Hoshiarpur,Mukerian APMC,Wheat,HD-2967,FAQ,2026-12-17,2400,2600,NA,8.0\n"
        "Telangana,Warangal,Warangal APMC,Tomato,Local,,16-Dec-2026,1800,2000,2150,5\n"
        "Punjab,Ludhiana,Ludhiana APMC,Potato,Jyoti,FAQ,15-12-2026,0,0,0,2\n"
        "Andhra Pradesh,Guntur,Guntur APMC,Cotton,Desi,FAQ,19/12/2026,9500,9000,9200,3\n"
        "Andhra Pradesh,Guntur,Guntur APMC,Chilli,Teja,FAQ,not-a-date,5000,6000,5500,1\n"
        "Andhra Pradesh,Guntur,Guntur APMC,Rice,BPT,FAQ,19/12/2026,-500,2500,2400,1\n"
        "Andhra Pradesh,Guntur,Guntur APMC,Maize,Local,FAQ,19/12/2026,abc,2500,2400,1\n",
        encoding="utf-8",
    )

    parsed = parse_mandi_csv(dirty)
    assert parsed["totalRows"] == 9
    assert parsed["duplicateInFileCount"] == 1
    assert parsed["invalidCount"] == 5
    assert len(parsed["validRecords"]) == 3

    by_market = {r["market"]: r for r in parsed["validRecords"]}

    onion = by_market["Lasalgaon APMC"]
    assert onion["arrivalDate"] == "2026-12-18"
    assert onion["minPrice"] == 2100.0
    assert onion["maxPrice"] == 2500.0
    assert onion["modalPrice"] == 2350.0
    assert onion["quantity"] == 12.5
    assert onion["quantityUnit"] == "tonnes"

    # Missing modal price must NOT be fabricated as (2400+2600)/2 = 2500
    wheat = by_market["Mukerian APMC"]
    assert wheat["arrivalDate"] == "2026-12-17"
    assert wheat["modalPrice"] is None
    assert "missing_modal_price" in wheat["dataWarnings"]

    # Out-of-range modal price preserved with warning
    tomato = by_market["Warangal APMC"]
    assert tomato["arrivalDate"] == "2026-12-16"
    assert tomato["grade"] == "Unspecified"
    assert tomato["modalPrice"] == 2150.0
    assert "modal_price_outside_min_max_range" in tomato["dataWarnings"]
    assert "missing_grade_set_to_unspecified" in tomato["dataWarnings"]


def test_mandi_api_endpoints_and_freshness_labels(mandi_client):
    client, db, _summary = mandi_client

    # Summary
    s_res = client.get("/api/mandi/summary")
    assert s_res.status_code == 200
    s_data = s_res.get_json()["data"]
    assert s_data["totalRecords"] == 26
    assert s_data["totalStates"] == 3
    assert s_data["totalDistricts"] == 9
    assert s_data["totalMarkets"] == 12
    assert s_data["latestArrivalDate"] == "2026-12-19"
    assert s_data["dataSource"] == "agmarknet_csv"

    # Commodities + typo search
    c_res = client.get("/api/mandi/commodities")
    assert c_res.status_code == 200
    assert c_res.get_json()["data"]["count"] == 17

    rad_res = client.get("/api/mandi/commodities?search=radish")
    assert rad_res.status_code == 200
    assert rad_res.get_json()["data"]["commodities"][0]["commodityNormalized"] == "Radish"

    # Locations
    st_res = client.get("/api/mandi/states")
    assert st_res.get_json()["data"]["states"] == ["Andhra Pradesh", "Punjab", "Telangana"]

    dist_res = client.get("/api/mandi/districts?state=Andhra Pradesh")
    assert len(dist_res.get_json()["data"]["districts"]) == 7

    mkt_res = client.get("/api/mandi/markets?state=Andhra Pradesh&district=Prakasam")
    assert [m["market"] for m in mkt_res.get_json()["data"]["markets"]] == ["Darsi APMC", "Maddipadu APMC"]

    # Filtered prices: crop alias 'rice' matches Paddy(Common) + Paddy(Fine/Superfine/Grade A)
    p_res = client.get("/api/mandi/prices?crop=rice&state=Andhra Pradesh&date=19/12/2026")
    assert p_res.status_code == 200
    p_data = p_res.get_json()["data"]
    assert p_data["pagination"]["total"] == 8
    assert all(p["isActualPrice"] is True for p in p_data["prices"])
    assert all(p["priceUnit"] == "INR/quintal" for p in p_data["prices"])

    # Invalid date returns 400
    bad_date = client.get("/api/mandi/prices?date=99/99/2026")
    assert bad_date.status_code == 400

    # Empty result returns honest no-data message
    empty_res = client.get("/api/mandi/prices?crop=wheat&state=Maharashtra")
    assert empty_res.status_code == 200
    assert empty_res.get_json()["data"]["prices"] == []
    assert empty_res.get_json()["data"]["metadata"]["hasMatchingRecords"] is False

    # Latest price for crop & market (Bhadrachalam has 2 Paddy varieties on same date — neither averaged!)
    latest_res = client.get("/api/mandi/prices/latest?crop=rice&market=Bhadrachalam APMC")
    assert latest_res.status_code == 200
    l_data = latest_res.get_json()["data"]
    assert l_data["price"]["modalPrice"] in (3000.0, 3500.0)
    assert len(l_data["allMatchingVarieties"]) == 2
    assert l_data["lastUpdatedDate"] == "2026-12-19"

    # Latest price validation & 404
    assert client.get("/api/mandi/prices/latest").status_code == 400
    missing_res = client.get("/api/mandi/prices/latest?crop=apple&market=Darsi APMC")
    assert missing_res.status_code == 404
    assert missing_res.get_json()["details"]["isActualPrice"] is False

    # Historical price honesty check
    hist_info = build_freshness_info("2025-01-10")
    assert hist_info["isHistorical"] is True
    assert hist_info["isToday"] is False
    assert "Historical price" in hist_info["priceFreshnessLabel"]


def test_market_comparison_and_recommendations_use_real_mandi_data(mandi_client):
    client, db, _summary = mandi_client

    # Paddy ('rice') in Prakasam, AP -> real Darsi APMC (₹3,200) and Maddipadu APMC (₹2,800)
    comp_res = client.post(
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
            },
            "saveHistory": True,
        },
    )
    assert comp_res.status_code == 200
    data = comp_res.get_json()["data"]
    assert data["dataSourceInfo"]["mode"] == "agmarknet_mandi"
    assert data["dataSourceInfo"]["isActualPrice"] is True
    assert data["dataSourceInfo"]["locationMatchLevel"] == "district"
    assert len(data["markets"]) == 2
    assert data["bestMarket"]["name"] == "Darsi APMC"
    assert data["bestMarket"]["pricePerQuintal"] == 3200
    assert data["bestMarket"]["unloadingCost"] == 360  # 20 q * ₹18/q
    assert data["bestMarket"]["netProceeds"] == (
        data["bestMarket"]["grossRevenue"] - data["bestMarket"]["totalExpenses"]
    )
    assert data["markets"][0]["netProceeds"] >= data["markets"][1]["netProceeds"]

    # Net earnings ranking beats highest headline mandi price when transport cost makes distant mandi worse
    override_res = client.post(
        "/api/markets/compare",
        json={
            "cropInput": {
                "location": "Prakasam, Andhra Pradesh",
                "cropId": "rice",
                "quantity": 20,
                "unit": "quintals",
                "qualityGrade": "B",
                "harvestDate": "2026-12-18",
                "maxWaitDays": 5,
                "storageAvailability": "basic",
            },
            "costParams": {
                "marketDistances": {
                    "Darsi APMC": 350,      # Much farther -> higher transport beats ₹400/q price edge
                    "Maddipadu APMC": 10,
                },
                "otherCosts": 100,
            },
        },
    )
    assert override_res.status_code == 200
    ov_data = override_res.get_json()["data"]
    assert ov_data["summary"]["highestHeadlinePriceMarket"] == "Darsi APMC"
    assert ov_data["bestMarket"]["name"] == "Maddipadu APMC"
    assert ov_data["bestMarket"]["otherCosts"] == 100

    # Invalid negative costParams rejected
    bad_cost = client.post(
        "/api/markets/compare",
        json={
            "cropInput": {
                "location": "Prakasam, Andhra Pradesh",
                "cropId": "rice",
                "quantity": 20,
                "unit": "quintals",
                "qualityGrade": "B",
                "harvestDate": "2026-12-18",
                "maxWaitDays": 5,
                "storageAvailability": "basic",
            },
            "costParams": {"unloadingPerQuintal": -5},
        },
    )
    assert bad_cost.status_code == 400

    # Non-seeded mandi commodity ('cotton') works in /api/crops/details & /api/recommendations
    cotton_input = {
        "location": "Prakasam, Andhra Pradesh",
        "cropId": "cotton",
        "quantity": 10,
        "unit": "quintals",
        "qualityGrade": "A",
        "harvestDate": "2026-12-18",
        "maxWaitDays": 10,
        "storageAvailability": "proper",
    }
    cotton_rec = client.post("/api/recommendations", json={"cropInput": cotton_input})
    assert cotton_rec.status_code == 200
    cr = cotton_rec.get_json()["data"]
    assert cr["dataSourceInfo"]["isActualPrice"] is True
    assert cr["bestMarket"]["name"] == "Darsi APMC"
    assert cr["bestMarket"]["pricePerQuintal"] == 9200
    assert cr["decision"]["sellNow"]["netProceeds"] == cr["bestMarket"]["netProceeds"]
    # Single-date CSV must not fabricate future wait gains
    assert cr["decision"]["action"] == "sell_now"
    assert "Single-Date" in cr["decision"]["risks"][0]["title"]

    # Non-seeded mandi commodity with NO match in Maharashtra returns honest no_data (no fabricated demo!)
    cotton_miss = client.post(
        "/api/markets/compare",
        json={"cropInput": {**cotton_input, "location": "Nashik, Maharashtra"}},
    )
    assert cotton_miss.status_code == 200
    cm = cotton_miss.get_json()["data"]
    assert cm["markets"] == []
    assert cm["bestMarket"] is None
    assert cm["dataSourceInfo"]["mode"] == "no_data"
    assert len(cm["dataSourceInfo"]["availableLocationsForCrop"]) == 2

    # Seeded crop ('wheat') with no matching mandi records falls back honestly to clearly labelled demo_fallback
    wheat_fb = client.post(
        "/api/markets/compare",
        json={
            "cropInput": {
                "location": "Nashik, Maharashtra",
                "cropId": "wheat",
                "quantity": 35,
                "unit": "quintals",
                "qualityGrade": "A",
                "harvestDate": "2026-12-16",
                "maxWaitDays": 10,
                "storageAvailability": "proper",
            }
        },
    )
    assert wheat_fb.status_code == 200
    wf = wheat_fb.get_json()["data"]
    assert wf["dataSourceInfo"]["mode"] == "demo_fallback"
    assert wf["dataSourceInfo"]["demoSource"] == "mapped_mandis"
    assert wf["dataSourceInfo"]["isDemoFallback"] is True
    assert wf["dataSourceInfo"]["isActualPrice"] is False
    assert len(wf["markets"]) == 23
    assert all(m["isDemoFallback"] is True and m["isActualPrice"] is False and m["hasCoordinates"] is True for m in wf["markets"])
    assert all(m["distanceKm"] is None and m["transportCost"] is None for m in wf["markets"])

    # Opting out of demo fallback returns no_data cleanly
    no_fb = client.post(
        "/api/markets/compare",
        json={
            "cropInput": {
                "location": "Nashik, Maharashtra",
                "cropId": "wheat",
                "quantity": 35,
                "unit": "quintals",
                "qualityGrade": "A",
                "harvestDate": "2026-12-16",
                "maxWaitDays": 10,
                "storageAvailability": "proper",
            },
            "includeDemoFallback": False,
        },
    )
    assert no_fb.status_code == 200
    assert no_fb.get_json()["data"]["dataSourceInfo"]["mode"] == "no_data"
    assert no_fb.get_json()["data"]["markets"] == []
