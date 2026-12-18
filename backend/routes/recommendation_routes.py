"""Selling recommendation and Sell Now vs Wait routes."""

from flask import Blueprint, request

from services.calculation_service import evaluate_sell_decision
from services.market_service import compare_markets_and_summarize, get_all_crops
from services.recommendation_service import generate_recommendation
from utils.formatters import api_error, api_success
from utils.validators import validate_crop_submission

recommendation_bp = Blueprint("recommendations", __name__)


@recommendation_bp.route("/api/recommendations", methods=["POST"])
def create_recommendation():
    payload = request.get_json(silent=True) or {}
    crop_input = payload.get("cropInput") if isinstance(payload.get("cropInput"), dict) else payload

    valid_ids = {c["id"] for c in get_all_crops()}
    errors = validate_crop_submission(crop_input, valid_crop_ids=valid_ids)
    if errors:
        return api_error("Invalid crop details for recommendation.", 400, details=errors)

    language = str(payload.get("language") or "en")
    save = bool(payload.get("save", True))
    result = generate_recommendation(crop_input=crop_input, language=language, save=save)
    return api_success(result)


@recommendation_bp.route("/api/recommendations/sell-decision", methods=["POST"])
def sell_decision():
    payload = request.get_json(silent=True) or {}
    crop_input = payload.get("cropInput") if isinstance(payload.get("cropInput"), dict) else payload

    valid_ids = {c["id"] for c in get_all_crops()}
    errors = validate_crop_submission(crop_input, valid_crop_ids=valid_ids)
    if errors:
        return api_error("Invalid crop details for sell decision.", 400, details=errors)

    comparison = compare_markets_and_summarize(crop_input=crop_input, wait_days=0, save_history=False)
    best_market = comparison["bestMarket"]
    if not best_market:
        return api_error("No markets available for comparison.", 404)

    decision = evaluate_sell_decision(best_market, comparison["crop"], crop_input)
    return api_success({
        "crop": comparison["crop"],
        "bestMarket": best_market,
        "runnerUpMarket": comparison["runnerUpMarket"],
        "decision": decision,
    })
