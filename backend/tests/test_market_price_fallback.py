"""Tests for the centralized Global Mock Market Price Fallback System."""

from pathlib import Path

import mongomock
import pytest

from app import create_app
from services.mandi_import_service import import_mandi_csv_to_db
from services.market_price_service import (
    DEMO_TOOLTIP_TEXT,
    generate_deterministic_demo_price,
    resolve_market_price,
)


@pytest.fixture()
def fallback_client(tmp_path):
    db = mongomock.MongoClient().db
    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(
        'State,District,Market,Commodity,Variety,Grade,Arrival_Date,Min_x0020_Price,Max_x0020_Price,Modal_x0020_Price\n'
        '"Andhra Pradesh",Prakasam,"Darsi APMC","Paddy(Fine/Superfine/Grade A)","B P T",Local,19/12/2026,3000,3250,3200\n',
        encoding="utf-8",
    )
    import_mandi_csv_to_db(csv_path, db)
    app = create_app({"TESTING": True}, db_override=db)
    return app.test_client(), db


def test_real_price_takes_priority_over_demo_fallback(fallback_client):
    client, db = fallback_client
    before_count = db["mandi_prices"].count_documents({})

    resolved = resolve_market_price(
        crop="rice",
        state="Andhra Pradesh",
        district="Prakasam",
        market="Darsi APMC",
        db=db,
    )
    assert resolved is not None
    assert resolved["priceType"] == "REAL"
    assert resolved["isActualPrice"] is True
    assert resolved["isDemoFallback"] is False
    assert resolved["pricePerQuintal"] == 3200.0
    assert resolved["priceSource"] == "agmarknet_mandi"
    assert resolved["disclaimer"] is None

    # API endpoint also returns REAL price
    res = client.get("/api/market-prices/resolve?crop=rice&state=Andhra%20Pradesh&district=Prakasam&market=Darsi%20APMC")
    assert res.status_code == 200
    body = res.get_json()["data"]["price"]
    assert body["priceType"] == "REAL"
    assert body["pricePerQuintal"] == 3200.0

    # Database safety: no extra records inserted
    assert db["mandi_prices"].count_documents({}) == before_count


def test_missing_real_price_returns_deterministic_demo_and_never_mutates_db(fallback_client):
    client, db = fallback_client
    before_mandi = db["mandi_prices"].count_documents({})
    before_crops = db["crops"].count_documents({})

    p1 = resolve_market_price(
        crop="wheat",
        variety="Lokwan",
        state="Telangana",
        district="Hyderabad",
        market="Bowenpally Market Yard",
        db=db,
    )
    p2 = resolve_market_price(
        crop="wheat",
        variety="Lokwan",
        state="Telangana",
        district="Hyderabad",
        market="Bowenpally Market Yard",
        db=db,
    )
    assert p1 == p2 or (p1["pricePerQuintal"] == p2["pricePerQuintal"])
    assert p1["priceType"] == "DEMO"
    assert p1["isActualPrice"] is False
    assert p1["isDemoFallback"] is True
    assert p1["pricePerQuintal"] > 0
    assert p1["priceUnit"] == "INR/quintal"
    assert p1["disclaimer"] == DEMO_TOOLTIP_TEXT
    assert p1["generatedAt"]

    # API /latest with includeDemoFallback=true returns 200 DEMO instead of 404
    latest_res = client.get("/api/mandi/prices/latest?crop=wheat&market=Bowenpally%20Market%20Yard&includeDemoFallback=true")
    assert latest_res.status_code == 200
    ldata = latest_res.get_json()["data"]
    assert ldata["priceType"] == "DEMO"
    assert ldata["isDemoFallback"] is True
    assert ldata["price"]["pricePerQuintal"] > 0

    # API /directory with includeDemoFallback=true populates missing directory prices
    dir_res = client.get("/api/mandi/directory?state=Telangana&crop=wheat&includeDemoFallback=true")
    assert dir_res.status_code == 200
    markets = dir_res.get_json()["data"]["markets"]
    assert len(markets) > 0
    assert all(isinstance(m["pricePerQuintal"], (int, float)) and m["pricePerQuintal"] > 0 for m in markets)

    # Database safety: zero mock inserts
    assert db["mandi_prices"].count_documents({}) == before_mandi
    assert db["crops"].count_documents({}) == before_crops


def test_different_crops_and_unknown_crop_on_empty_db():
    empty_db = mongomock.MongoClient().db

    wheat = resolve_market_price(crop="wheat", state="Telangana", district="Hyderabad", market="Bowenpally", db=empty_db)
    cotton = resolve_market_price(crop="cotton", state="Telangana", district="Hyderabad", market="Bowenpally", db=empty_db)
    chilli = resolve_market_price(crop="chilli", state="Telangana", district="Hyderabad", market="Bowenpally", db=empty_db)
    unknown = resolve_market_price(crop="dragonfruit-exotic", state="Telangana", district="Hyderabad", market="Bowenpally", db=empty_db)

    assert wheat["pricePerQuintal"] < cotton["pricePerQuintal"] < chilli["pricePerQuintal"]
    assert unknown["isGenericEstimate"] is True
    assert unknown["priceSource"] == "demo_generic_estimate"
    assert unknown["pricePerQuintal"] > 0


def test_batch_resolve_endpoint(fallback_client):
    client, _db = fallback_client
    res = client.post(
        "/api/market-prices/batch",
        json={
            "items": [
                {"crop": "rice", "state": "Andhra Pradesh", "district": "Prakasam", "market": "Darsi APMC"},
                {"crop": "onion", "state": "Telangana", "district": "Hyderabad", "market": "Bowenpally Market Yard"},
            ]
        },
    )
    assert res.status_code == 200
    prices = res.get_json()["data"]["prices"]
    assert len(prices) == 2
    assert prices[0]["priceType"] == "REAL"
    assert prices[1]["priceType"] == "DEMO"


def test_demo_records_include_consistent_min_modal_max_qty_date_and_history():
    empty_db = mongomock.MongoClient().db
    target_crops = [
        "tomato",
        "onion",
        "rice",
        "paddy",
        "cotton",
        "maize",
        "chilli",
        "turmeric",
        "groundnut",
        "wheat",
        "potato",
        "soybean",
    ]
    seen_prices = set()
    for crop in target_crops:
        rec = resolve_market_price(
            crop=crop,
            state="Telangana",
            district="Hyderabad",
            market="Bowenpally Market Yard",
            db=empty_db,
        )
        assert rec is not None
        assert rec["dataSourceClassification"] == "DEMO"
        assert rec["isGenericEstimate"] is False
        assert rec["minPrice"] > 0
        assert rec["minPrice"] <= rec["modalPrice"] <= rec["maxPrice"]
        assert rec["pricePerQuintal"] == rec["modalPrice"]
        assert rec["availableQuantityQuintals"] >= 80
        assert rec["arrivalDate"]
        assert rec["priceDateDisplay"]
        assert rec["variety"]
        assert len(rec["priceHistory"]) == 8
        assert any(pt["day"] == "Today" and pt["price"] == rec["modalPrice"] for pt in rec["priceHistory"])
        seen_prices.add(rec["modalPrice"])

    # Different crops must yield distinct realistic prices
    assert len(seen_prices) >= 9

    # Same crop at different mandis must yield consistent deterministic prices
    m1 = resolve_market_price(crop="chilli", state="Andhra Pradesh", district="Guntur", market="Guntur", db=empty_db)
    m2 = resolve_market_price(crop="chilli", state="Andhra Pradesh", district="Guntur", market="Guntur", db=empty_db)
    assert m1["modalPrice"] == m2["modalPrice"]
    assert m1["minPrice"] == m2["minPrice"]
    assert m1["maxPrice"] == m2["maxPrice"]
    assert m1["availableQuantityQuintals"] == m2["availableQuantityQuintals"]


def test_canonical_crop_baselines_and_stale_reference_cannot_override():
    from database.db import SEED_CROPS
    from services.market_price_service import CROP_PRICE_BASELINES, generate_deterministic_demo_price

    seed_by_id = {c["id"]: c for c in SEED_CROPS}
    for cid in ("rice", "onion", "potato", "soybean", "wheat", "tomato"):
        assert CROP_PRICE_BASELINES[cid]["ref"] == seed_by_id[cid]["referencePricePerQuintal"]
        assert list(CROP_PRICE_BASELINES[cid]["range"]) == seed_by_id[cid]["typicalRange"]

    # Stale caller-supplied reference_price must NOT override canonical range for rice
    stale_override = generate_deterministic_demo_price(
        crop="rice",
        state="Telangana",
        district="Hyderabad",
        market="Bowenpally Market Yard",
        reference_price=9999,
        typical_range=[9000, 11000],
    )
    assert 2150 <= stale_override["modalPrice"] <= 2550


def test_gemini_context_enriches_actual_and_demo_markets_without_double_counting(fallback_client):
    from routes.ai_routes import _build_verified_context
    from services.market_price_service import resolve_distance_and_transport

    _client, _db = fallback_client

    # 1. Actual AGMARKNET crop (rice at Darsi APMC)
    actual_ctx = _build_verified_context({
        "cropInput": {
            "cropId": "rice",
            "location": "Ongole, Andhra Pradesh",
            "state": "Andhra Pradesh",
            "district": "Prakasam",
            "quantity": 20,
            "unit": "quintals",
            "qualityGrade": "A",
            "harvestDate": "2026-12-18",
            "maxWaitDays": 5,
            "storageAvailability": "basic",
        }
    })
    assert len(actual_ctx["rankedMarkets"]) >= 1
    am = actual_ctx["rankedMarkets"][0]
    assert am["name"] == "Darsi APMC"
    assert am["dataSourceClassification"] == "REAL"
    assert am["crop"]
    assert am["minPrice"] == 3000.0
    assert am["maxPrice"] == 3250.0
    assert am["modalPrice"] == 3200.0
    assert am["priceUnit"] == "INR/quintal"
    assert am["arrivalDate"] == "2026-12-19"
    assert am["distanceKm"] == 60
    assert am["transportCost"] == 1200
    expected_non_transport = am["loadingCost"] + am["unloadingCost"] + am["marketFees"] + am["storageCost"] + am["spoilageLoss"] + am["otherCosts"]
    assert am["totalExpenses"] == round(expected_non_transport + am["transportCost"])
    assert am["netProceeds"] == round(am["grossRevenue"] - am["totalExpenses"])

    # 2. Demo fallback crop (onion in Nashik)
    demo_ctx = _build_verified_context({
        "cropInput": {
            "cropId": "onion",
            "location": "Nashik, Maharashtra",
            "quantity": 15,
            "unit": "quintals",
            "qualityGrade": "B",
            "harvestDate": "2026-12-18",
            "maxWaitDays": 5,
            "storageAvailability": "basic",
        }
    })
    assert len(demo_ctx["rankedMarkets"]) > 0
    dm = demo_ctx["rankedMarkets"][0]
    assert dm["dataSourceClassification"] == "DEMO"
    assert dm["minPrice"] > 0
    assert dm["minPrice"] <= dm["modalPrice"] <= dm["maxPrice"]
    assert dm["availableQuantityQuintals"] >= 80
    assert dm["arrivalDate"]
    assert dm["distanceKm"] > 0
    assert dm["transportCost"] == dm["distanceKm"] * 20
    dm_non_transport = dm["loadingCost"] + dm["unloadingCost"] + dm["marketFees"] + dm["storageCost"] + dm["spoilageLoss"] + dm["otherCosts"]
    assert dm["totalExpenses"] == round(dm_non_transport + dm["transportCost"])
    assert dm["netProceeds"] == round(dm["grossRevenue"] - dm["totalExpenses"])

    # 3. Distance resolver deterministic fallback for unmapped market
    d1 = resolve_distance_and_transport({"state": "Andhra Pradesh", "district": "Unknown", "market": "Unknown Yard"}, "Nashik, Maharashtra")
    d2 = resolve_distance_and_transport({"state": "Andhra Pradesh", "district": "Unknown", "market": "Unknown Yard"}, "Nashik, Maharashtra")
    assert d1 == d2 and d1[0] > 0 and d1[1] == d1[0] * 20
