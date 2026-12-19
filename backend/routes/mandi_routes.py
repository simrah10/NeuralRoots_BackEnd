"""Flask API routes for imported AGMARKNET mandi market prices."""

from flask import Blueprint, request

from services.mandi_service import (
    get_dashboard_summary,
    get_latest_mandi_price,
    get_mandi_commodities,
    get_mandi_locations,
    get_mandi_market_detail,
    get_mandi_price_history,
    get_mandi_summary,
    get_unified_mandi_directory,
    query_mandi_prices,
)
from utils.formatters import api_error, api_success

mandi_bp = Blueprint("mandi", __name__)


def _parse_bool(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


@mandi_bp.route("/api/mandi/summary", methods=["GET"])
def mandi_summary():
    return api_success(get_mandi_summary())


@mandi_bp.route("/api/dashboard/summary", methods=["GET"])
def dashboard_summary():
    return api_success(get_dashboard_summary())


@mandi_bp.route("/api/mandi/directory", methods=["GET"])
def mandi_directory():
    state = request.args.get("state")
    district = request.args.get("district")
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    include_unmapped = request.args.get("includeUnmapped", "true").strip().lower() not in ("0", "false", "no")
    include_demo_fallback = _parse_bool(request.args.get("includeDemoFallback"))
    return api_success(
        get_unified_mandi_directory(
            state=state,
            district=district,
            crop=crop,
            include_unmapped=include_unmapped,
            include_demo_fallback=include_demo_fallback,
        )
    )


@mandi_bp.route("/api/mandi/markets/<path:market_id>", methods=["GET"])
def mandi_market_detail(market_id: str):
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    try:
        detail = get_mandi_market_detail(market_id=market_id, crop=crop)
    except ValueError as exc:
        return api_error(str(exc), 400)
    if not detail:
        return api_error(f"Mandi market '{market_id}' not found.", 404)
    return api_success(detail)


@mandi_bp.route("/api/mandi/commodities", methods=["GET"])
def mandi_commodities():
    state = request.args.get("state")
    district = request.args.get("district")
    market = request.args.get("market")
    search = request.args.get("search") or request.args.get("q")
    return api_success(
        get_mandi_commodities(state=state, district=district, market=market, search=search)
    )


@mandi_bp.route("/api/mandi/locations", methods=["GET"])
def mandi_locations():
    state = request.args.get("state")
    district = request.args.get("district")
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    return api_success(get_mandi_locations(state=state, district=district, crop=crop))


@mandi_bp.route("/api/mandi/states", methods=["GET"])
def mandi_states():
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    data = get_mandi_locations(crop=crop)
    return api_success({"states": data["states"], "metadata": data["metadata"]})


@mandi_bp.route("/api/mandi/districts", methods=["GET"])
def mandi_districts():
    state = request.args.get("state")
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    data = get_mandi_locations(state=state, crop=crop)
    return api_success({
        "districts": data["districts"],
        "districtNames": data["districtNames"],
        "metadata": data["metadata"],
    })


@mandi_bp.route("/api/mandi/markets", methods=["GET"])
def mandi_markets():
    state = request.args.get("state")
    district = request.args.get("district")
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    data = get_mandi_locations(state=state, district=district, crop=crop)
    return api_success({"markets": data["markets"], "metadata": data["metadata"]})


@mandi_bp.route("/api/mandi/prices", methods=["GET"])
def mandi_prices():
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    state = request.args.get("state")
    district = request.args.get("district")
    market = request.args.get("market")
    variety = request.args.get("variety")
    grade = request.args.get("grade")
    date = request.args.get("date")
    date_from = request.args.get("dateFrom") or request.args.get("fromDate")
    date_to = request.args.get("dateTo") or request.args.get("toDate")
    latest_only = _parse_bool(request.args.get("latestOnly"))
    sort_by = request.args.get("sortBy") or "arrivalDate"
    order = request.args.get("order")

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        return api_error("Query parameter 'page' must be a positive integer.", 400)

    try:
        limit = min(200, max(1, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        return api_error("Query parameter 'limit' must be an integer between 1 and 200.", 400)

    try:
        result = query_mandi_prices(
            crop=crop,
            state=state,
            district=district,
            market=market,
            variety=variety,
            grade=grade,
            date=date,
            date_from=date_from,
            date_to=date_to,
            latest_only=latest_only,
            sort_by=sort_by,
            order=order,
            page=page,
            limit=limit,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)

    return api_success(result)


@mandi_bp.route("/api/mandi/prices/crop/<crop_id>", methods=["GET"])
def mandi_prices_for_crop(crop_id: str):
    state = request.args.get("state")
    district = request.args.get("district")
    market = request.args.get("market")
    variety = request.args.get("variety")
    grade = request.args.get("grade")
    date = request.args.get("date")
    date_from = request.args.get("dateFrom") or request.args.get("fromDate")
    date_to = request.args.get("dateTo") or request.args.get("toDate")
    latest_only = _parse_bool(request.args.get("latestOnly"))
    sort_by = request.args.get("sortBy") or "arrivalDate"
    order = request.args.get("order")

    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        return api_error("Query parameter 'page' must be a positive integer.", 400)
    try:
        limit = min(200, max(1, int(request.args.get("limit", 50))))
    except (TypeError, ValueError):
        return api_error("Query parameter 'limit' must be an integer between 1 and 200.", 400)

    try:
        result = query_mandi_prices(
            crop=crop_id,
            state=state,
            district=district,
            market=market,
            variety=variety,
            grade=grade,
            date=date,
            date_from=date_from,
            date_to=date_to,
            latest_only=latest_only,
            sort_by=sort_by,
            order=order,
            page=page,
            limit=limit,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
    return api_success(result)


@mandi_bp.route("/api/mandi/prices/history", methods=["GET"])
def mandi_price_history():
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    state = request.args.get("state")
    district = request.args.get("district")
    market = request.args.get("market")
    variety = request.args.get("variety")
    grade = request.args.get("grade")
    date_from = request.args.get("dateFrom") or request.args.get("fromDate")
    date_to = request.args.get("dateTo") or request.args.get("toDate")

    if not crop or not crop.strip():
        return api_error("Query parameter 'crop' (or 'commodity'/'cropId') is required.", 400)

    try:
        result = get_mandi_price_history(
            crop=crop,
            state=state,
            district=district,
            market=market,
            variety=variety,
            grade=grade,
            date_from=date_from,
            date_to=date_to,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
    return api_success(result)


@mandi_bp.route("/api/mandi/prices/latest", methods=["GET"])
def mandi_latest_price():
    crop = request.args.get("crop") or request.args.get("commodity") or request.args.get("cropId")
    market = request.args.get("market")
    state = request.args.get("state")
    district = request.args.get("district")
    variety = request.args.get("variety")
    grade = request.args.get("grade")
    include_demo_fallback = _parse_bool(request.args.get("includeDemoFallback"))

    if not crop or not crop.strip():
        return api_error("Query parameter 'crop' (or 'commodity'/'cropId') is required.", 400)

    try:
        result = get_latest_mandi_price(
            crop=crop,
            market=market,
            state=state,
            district=district,
            variety=variety,
            grade=grade,
            include_demo_fallback=include_demo_fallback,
        )
    except ValueError as exc:
        return api_error(str(exc), 400)

    if not result:
        return api_error(
            f"No actual AGMARKNET mandi price records found for crop '{crop}'"
            + (f" at market '{market}'" if market else "")
            + ".",
            404,
            details={"code": "no_mandi_data", "isActualPrice": False},
        )

    return api_success(result)
