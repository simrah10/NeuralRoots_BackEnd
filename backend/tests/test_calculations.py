"""Tests for calculation engine and JavaScript-to-Python parity."""

import json
import subprocess
from pathlib import Path

import mongomock
import pytest

from database.db import init_db
from services.calculation_service import (
    calculate_simulation,
    compare_all_markets,
    evaluate_sell_decision,
    to_quintals,
)
from services.market_service import get_all_crops, get_all_markets

FRONTEND_DIR = Path(r"C:\Users\abuba\Desktop\Agriculture.fend")


@pytest.fixture()
def mock_db():
    client = mongomock.MongoClient()
    db = client["neuralroots_calc_test"]
    init_db(db)
    return db


def _crop_dict_by_id(crops: list[dict], crop_id: str) -> dict:
    return next(c for c in crops if c["id"] == crop_id)


def test_unit_conversions():
    assert to_quintals(100, "kg") == 1.0
    assert to_quintals(1200, "kg") == 12.0
    assert to_quintals(35, "quintals") == 35.0


def test_market_comparison_and_ranking(mock_db):
    crops = get_all_crops(db=mock_db)
    markets = get_all_markets(None, db=mock_db)

    crop_input = {
        "cropId": "wheat",
        "location": "Nashik, Maharashtra",
        "quantity": 35,
        "unit": "quintals",
        "qualityGrade": "A",
        "harvestDate": "2026-12-16",
        "maxWaitDays": 10,
        "storageAvailability": "proper",
    }
    wheat = _crop_dict_by_id(crops, "wheat")
    ranked = compare_all_markets(markets, wheat, crop_input, wait_days=0)

    assert len(ranked) == 5
    assert [m["netRank"] for m in ranked] == [1, 2, 3, 4, 5]
    for i in range(len(ranked) - 1):
        assert ranked[i]["netProceeds"] >= ranked[i + 1]["netProceeds"]


def test_sell_now_vs_wait_for_grain_and_perishable(mock_db):
    crops = get_all_crops(db=mock_db)
    markets = get_all_markets(None, db=mock_db)

    wheat_input = {
        "cropId": "wheat",
        "location": "Nashik, Maharashtra",
        "quantity": 35,
        "unit": "quintals",
        "qualityGrade": "A",
        "harvestDate": "2026-12-16",
        "maxWaitDays": 10,
        "storageAvailability": "proper",
    }
    wheat = _crop_dict_by_id(crops, "wheat")
    best_wheat = compare_all_markets(markets, wheat, wheat_input)[0]
    wheat_decision = evaluate_sell_decision(best_wheat, wheat, wheat_input)
    assert wheat_decision["action"] == "wait"
    assert wheat_decision["recommendedDays"] > 0
    assert wheat_decision["waitOption"] is not None

    tomato_input = {
        "cropId": "tomato",
        "location": "Pune, Maharashtra",
        "quantity": 1200,
        "unit": "kg",
        "qualityGrade": "A",
        "harvestDate": "2026-12-10",
        "maxWaitDays": 4,
        "storageAvailability": "basic",
    }
    tomato = _crop_dict_by_id(crops, "tomato")
    best_tomato = compare_all_markets(markets, tomato, tomato_input)[0]
    tomato_decision = evaluate_sell_decision(best_tomato, tomato, tomato_input)
    assert tomato_decision["action"] == "sell_now"
    assert tomato_decision["recommendedDays"] == 0


def test_simulation_calculation():
    res = calculate_simulation(
        price_per_quintal=2700,
        quantity_quintals=35,
        transport_cost=3975,
        storage_cost=0,
        spoilage_pct=0.2,
        loading_per_quintal=40,
        market_fee_rate=0.018,
    )
    assert res["grossRevenue"] == 94500
    assert res["loadingCost"] == 1400
    assert res["marketFees"] == 1701
    assert res["spoilageLoss"] == 189
    assert res["totalExpenses"] == 3975 + 1400 + 1701 + 0 + 189
    assert res["netProceeds"] == 94500 - res["totalExpenses"]


@pytest.mark.skipif(
    not (FRONTEND_DIR / "src" / "utils" / "calculations.js").exists(),
    reason="Frontend calculations.js not found on disk",
)
def test_exact_parity_with_frontend_javascript(mock_db):
    """Execute the frontend's calculations.js via Node.js and assert exact field-by-field parity."""
    crops = get_all_crops(db=mock_db)
    markets = get_all_markets(None, db=mock_db)

    scenarios = [
        {
            "cropId": "wheat",
            "location": "Nashik, Maharashtra",
            "quantity": 35,
            "unit": "quintals",
            "qualityGrade": "A",
            "harvestDate": "2026-12-16",
            "maxWaitDays": 10,
            "storageAvailability": "proper",
        },
        {
            "cropId": "tomato",
            "location": "Pune, Maharashtra",
            "quantity": 1200,
            "unit": "kg",
            "qualityGrade": "B",
            "harvestDate": "2026-12-10",
            "maxWaitDays": 4,
            "storageAvailability": "basic",
        },
        {
            "cropId": "onion",
            "location": "Indore, Madhya Pradesh",
            "quantity": 25.5,
            "unit": "quintals",
            "qualityGrade": "C",
            "harvestDate": "2026-12-12",
            "maxWaitDays": 7,
            "storageAvailability": "none",
        },
        {
            "cropId": "soybean",
            "location": "Nagpur, Maharashtra",
            "quantity": 500,
            "unit": "kg",
            "qualityGrade": "A",
            "harvestDate": "2026-12-15",
            "maxWaitDays": 14,
            "storageAvailability": "proper",
        },
    ]

    js_script = f"""
    import {{ compareAllMarkets, evaluateSellDecision, calculateSimulation }} from '{(FRONTEND_DIR / 'src' / 'utils' / 'calculations.js').as_uri()}';
    const scenarios = {json.dumps(scenarios)};
    const out = scenarios.map((input) => {{
      const ranked = compareAllMarkets(input, 0);
      const decision = evaluateSellDecision(ranked[0], input);
      const sim = calculateSimulation({{
        pricePerQuintal: ranked[0].pricePerQuintal + 150,
        quantityQuintals: ranked[0].quantityQuintals,
        transportCost: ranked[0].transportCost + 300,
        storageCost: 450,
        spoilagePct: 1.5,
        loadingPerQuintal: ranked[0].loadingPerQuintal,
        marketFeeRate: ranked[0].marketFeeRate,
      }});
      return {{ ranked, decision, sim }};
    }});
    console.log(JSON.stringify(out));
    """

    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_script],
        capture_output=True,
        text=True,
        check=True,
    )
    js_outputs = json.loads(proc.stdout)

    numeric_keys = [
        "pricePerQuintal",
        "pricePerKg",
        "quantityQuintals",
        "grossRevenue",
        "transportCost",
        "loadingCost",
        "marketFees",
        "storageCost",
        "spoilagePct",
        "spoilageLoss",
        "totalExpenses",
        "netProceeds",
        "netPerQuintal",
        "expenseRatioPct",
        "netRank",
    ]

    for idx, crop_input in enumerate(scenarios):
        crop = _crop_dict_by_id(crops, crop_input["cropId"])
        py_ranked = compare_all_markets(markets, crop, crop_input, wait_days=0)
        js_ranked = js_outputs[idx]["ranked"]

        assert [m["id"] for m in py_ranked] == [m["id"] for m in js_ranked]
        for py_m, js_m in zip(py_ranked, js_ranked):
            for key in numeric_keys:
                assert py_m[key] == js_m[key], f"Mismatch on {crop_input['cropId']} {py_m['id']} {key}: {py_m[key]} vs {js_m[key]}"

        py_dec = evaluate_sell_decision(py_ranked[0], crop, crop_input)
        js_dec = js_outputs[idx]["decision"]
        assert py_dec["action"] == js_dec["action"]
        assert py_dec["recommendedDays"] == js_dec["recommendedDays"]
        assert py_dec["estimatedDifference"] == js_dec["estimatedDifference"]
        assert py_dec["sellNow"]["netProceeds"] == js_dec["sellNow"]["netProceeds"]
        if js_dec["waitOption"]:
            assert py_dec["waitOption"]["netProceeds"] == js_dec["waitOption"]["netProceeds"]

        py_sim = calculate_simulation(
            price_per_quintal=py_ranked[0]["pricePerQuintal"] + 150,
            quantity_quintals=py_ranked[0]["quantityQuintals"],
            transport_cost=py_ranked[0]["transportCost"] + 300,
            storage_cost=450,
            spoilage_pct=1.5,
            loading_per_quintal=py_ranked[0]["loadingPerQuintal"],
            market_fee_rate=py_ranked[0]["marketFeeRate"],
        )
        assert py_sim == js_outputs[idx]["sim"]
