"""Market listing, comparison engine, and comparison history routes."""

from flask import Blueprint, request

from services.mandi_service import get_mandi_summary
from services.market_service import (
    compare_markets_and_summarize,
    get_all_markets,
    get_comparison_history,
    get_comparison_history_by_id,
    get_valid_crop_ids,
)
from utils.formatters import api_error, api_success
from utils.validators import VALID_SORTS, validate_cost_params, validate_crop_submission

market_bp = Blueprint("markets", __name__)

MARKET_TYPES = [
    "All",
    "Local Mandi",
    "Cooperative",
    "Regional APMC",
    "Wholesale Hub",
    "Terminal Market",
]


@market_bp.route("/api/markets", methods=["GET"])
def list_markets():
    market_type = request.args.get("type", "All")
    markets = get_all_markets(market_type=market_type)
    return api_success({
        "markets": markets,
        "marketTypes": MARKET_TYPES,
        "mandiSummary": get_mandi_summary(),
    })


@market_bp.route("/api/markets/compare", methods=["POST"])
def compare_markets():
    payload = request.get_json(silent=True) or {}
    crop_input = payload.get("cropInput") if isinstance(payload.get("cropInput"), dict) else payload

    valid_ids = get_valid_crop_ids()
    errors = validate_crop_submission(crop_input, valid_crop_ids=valid_ids)
    cost_params, cost_errors = validate_cost_params(payload.get("costParams"))
    errors.update(cost_errors)
    if errors:
        return api_error("Invalid crop comparison inputs.", 400, details=errors)

    sort_by = str(payload.get("sortBy") or "netProceeds")
    if sort_by not in VALID_SORTS:
        sort_by = "netProceeds"

    market_type = str(payload.get("marketType") or "All")
    try:
        wait_days = max(0.0, float(payload.get("waitDays", 0) or 0))
    except (TypeError, ValueError):
        return api_error("waitDays must be a valid non-negative number.", 400)

    save_history = bool(payload.get("saveHistory", False))
    use_mandi_data = payload.get("useMandiData", True) is not False
    include_all_locations = bool(payload.get("includeAllLocations", False))
    include_demo_fallback = payload.get("includeDemoFallback", True) is not False
    demo_source = str(payload.get("demoSource") or "mapped_mandis")

    try:
        result = compare_markets_and_summarize(
            crop_input=crop_input,
            wait_days=wait_days,
            sort_by=sort_by,
            market_type=market_type,
            save_history=save_history,
            use_mandi_data=use_mandi_data,
            include_all_locations=include_all_locations,
            include_demo_fallback=include_demo_fallback,
            demo_source=demo_source,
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


@market_bp.route("/api/history", methods=["GET"])
def list_history():
    try:
        limit = min(50, max(1, int(request.args.get("limit", 15))))
    except (TypeError, ValueError):
        limit = 15
    history = get_comparison_history(limit=limit)
    return api_success({"history": history})


@market_bp.route("/api/history/<history_id>", methods=["GET"])
def get_history_detail(history_id: str):
    try:
        entry = get_comparison_history_by_id(history_id)
    except ValueError as exc:
        return api_error(str(exc), 400)
    if not entry:
        return api_error("Comparison history record not found.", 404)
    return api_success({"entry": entry})
