"""What-If earnings simulator route with MongoDB persistence."""

import logging
from datetime import datetime, timezone

from flask import Blueprint, request
from pymongo.errors import PyMongoError

from database.db import DatabaseConnectionError, get_db
from services.calculation_service import calculate_simulation
from utils.formatters import api_error, api_success
from utils.validators import validate_simulation_payload

logger = logging.getLogger(__name__)

simulation_bp = Blueprint("simulation", __name__)


@simulation_bp.route("/api/simulator/calculate", methods=["POST"])
def run_simulation():
    payload = request.get_json(silent=True) or {}
    scenario = payload.get("scenario") if isinstance(payload.get("scenario"), dict) else payload
    baseline_input = payload.get("baseline") if isinstance(payload.get("baseline"), dict) else None

    errors = validate_simulation_payload(scenario)
    if errors:
        return api_error("Invalid simulation inputs.", 400, details=errors)

    sim_result = calculate_simulation(
        price_per_quintal=float(scenario["pricePerQuintal"]),
        quantity_quintals=float(scenario["quantityQuintals"]),
        transport_cost=float(scenario.get("transportCost", 0)),
        storage_cost=float(scenario.get("storageCost", 0)),
        spoilage_pct=float(scenario.get("spoilagePct", 0)),
        loading_per_quintal=float(scenario.get("loadingPerQuintal", 36)),
        market_fee_rate=float(scenario.get("marketFeeRate", 0.02)),
    )

    baseline_result = None
    net_diff = 0
    if baseline_input and not validate_simulation_payload(baseline_input):
        baseline_result = calculate_simulation(
            price_per_quintal=float(baseline_input["pricePerQuintal"]),
            quantity_quintals=float(baseline_input["quantityQuintals"]),
            transport_cost=float(baseline_input.get("transportCost", 0)),
            storage_cost=float(baseline_input.get("storageCost", 0)),
            spoilage_pct=float(baseline_input.get("spoilagePct", 0)),
            loading_per_quintal=float(baseline_input.get("loadingPerQuintal", 36)),
            market_fee_rate=float(baseline_input.get("marketFeeRate", 0.02)),
        )
        net_diff = sim_result["netProceeds"] - baseline_result["netProceeds"]

    simulation_id = None
    if payload.get("save"):
        try:
            db = get_db()
            doc = {
                "cropId": payload.get("cropId"),
                "marketId": payload.get("marketId"),
                "cropDetails": {
                    "cropId": payload.get("cropId"),
                    "quantityQuintals": float(scenario["quantityQuintals"]),
                },
                "pricePerQuintal": float(scenario["pricePerQuintal"]),
                "storageCost": float(scenario.get("storageCost", 0)),
                "transportCost": float(scenario.get("transportCost", 0)),
                "spoilagePct": float(scenario.get("spoilagePct", 0)),
                "baseline": baseline_result or {},
                "inputs": scenario,
                "calculatedResults": sim_result,
                "netDifference": net_diff,
                "createdAt": datetime.now(timezone.utc),
            }
            res = db["simulations"].insert_one(doc)
            simulation_id = str(res.inserted_id)
        except (PyMongoError, DatabaseConnectionError) as exc:
            logger.error("MongoDB error saving simulation: %s", type(exc).__name__)
            raise DatabaseConnectionError("Could not save simulation result.") from exc

    return api_success({
        "simulationId": simulation_id,
        "simulation": sim_result,
        "baseline": baseline_result,
        "netDifference": net_diff,
    })
