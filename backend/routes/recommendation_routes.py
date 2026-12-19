"""Selling recommendation and Sell Now vs Wait routes."""

from flask import Blueprint, request

from services.calculation_service import evaluate_sell_decision
from services.market_service import compare_markets_and_summarize, get_valid_crop_ids
from services.recommendation_service import generate_recommendation
from utils.formatters import api_error, api_success
from utils.validators import validate_cost_params, validate_crop_submission

recommendation_bp = Blueprint("recommendations", __name__)


@recommendation_bp.route("/api/recommendations", methods=["POST"])
def create_recommendation():
    payload = request.get_json(silent=True) or {}
    crop_input = payload.get("cropInput") if isinstance(payload.get("cropInput"), dict) else payload

    valid_ids = get_valid_crop_ids()
    errors = validate_crop_submission(crop_input, valid_crop_ids=valid_ids)
    cost_params, cost_errors = validate_cost_params(payload.get("costParams"))
    errors.update(cost_errors)
    if errors:
        return api_error("Invalid crop details for recommendation.", 400, details=errors)

    language = str(payload.get("language") or "en")
    save = bool(payload.get("save", True))
    try:
        result = generate_recommendation(
            crop_input=crop_input,
            language=language,
            save=save,
            use_mandi_data=payload.get("useMandiData", True) is not False,
            include_all_locations=bool(payload.get("includeAllLocations", False)),
            include_demo_fallback=payload.get("includeDemoFallback", True) is not False,
            demo_source=str(payload.get("demoSource") or "mapped_mandis"),
            state=payload.get("state"),
            district=payload.get("district"),
            market=payload.get("market"),
            variety=payload.get("variety"),
            grade=payload.get("grade"),
            arrival_date=payload.get("date") or payload.get("arrivalDate"),
            cost_params=cost_params,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
    return api_success(result)


@recommendation_bp.route("/api/recommendations/sell-decision", methods=["POST"])
def sell_decision():
    payload = request.get_json(silent=True) or {}
    crop_input = payload.get("cropInput") if isinstance(payload.get("cropInput"), dict) else payload

    valid_ids = get_valid_crop_ids()
    errors = validate_crop_submission(crop_input, valid_crop_ids=valid_ids)
    cost_params, cost_errors = validate_cost_params(payload.get("costParams"))
    errors.update(cost_errors)
    if errors:
        return api_error("Invalid crop details for sell decision.", 400, details=errors)

    try:
        comparison = compare_markets_and_summarize(
            crop_input=crop_input,
            wait_days=0,
            save_history=False,
            use_mandi_data=payload.get("useMandiData", True) is not False,
            include_all_locations=bool(payload.get("includeAllLocations", False)),
            include_demo_fallback=payload.get("includeDemoFallback", True) is not False,
            demo_source=str(payload.get("demoSource") or "mapped_mandis"),
            state=payload.get("state"),
            district=payload.get("district"),
            market=payload.get("market"),
            variety=payload.get("variety"),
            grade=payload.get("grade"),
            arrival_date=payload.get("date") or payload.get("arrivalDate"),
            cost_params=cost_params,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
    best_market = comparison["bestMarket"]
    if not best_market:
        return api_error(
            "No matching markets available for comparison.",
            404,
            details={"dataSourceInfo": comparison.get("dataSourceInfo")},
        )

    decision = evaluate_sell_decision(best_market, comparison["crop"], crop_input)
    return api_success({
        "crop": comparison["crop"],
        "bestMarket": best_market,
        "runnerUpMarket": comparison["runnerUpMarket"],
        "decision": decision,
        "dataSourceInfo": comparison.get("dataSourceInfo"),
    })
