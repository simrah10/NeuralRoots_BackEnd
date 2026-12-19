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
