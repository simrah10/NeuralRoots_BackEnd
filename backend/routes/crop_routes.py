"""Crop metadata and farmer crop-details submission routes."""

from flask import Blueprint, request

from services.calculation_service import QUALITY_GRADES, STORAGE_OPTIONS, evaluate_sell_decision
from services.mandi_service import get_mandi_commodities
from services.market_price_service import resolve_market_price
from services.market_service import (
    compare_markets_and_summarize,
    create_crop,
    get_all_crops,
    get_crop_by_id,
    get_valid_crop_ids,
    save_crop_submission,
)
from utils.formatters import api_error, api_success
from utils.validators import validate_cost_params, validate_crop_submission, validate_new_crop

crop_bp = Blueprint("crops", __name__)


@crop_bp.route("/api/crops", methods=["GET"])
def list_crops():
    crops = get_all_crops()
    for crop in crops:
        if not isinstance(crop.get("referencePricePerQuintal"), (int, float)) or crop["referencePricePerQuintal"] <= 0:
            fallback = resolve_market_price(crop=crop.get("id") or crop.get("name"), include_demo_fallback=True)
            if fallback:
                crop["referencePricePerQuintal"] = fallback["pricePerQuintal"]
                crop["priceType"] = fallback["priceType"]
                crop["isDemoFallback"] = fallback["isDemoFallback"]
                crop["priceSource"] = fallback["priceSource"]
    mandi_info = get_mandi_commodities()
    commodities = mandi_info.get("commodities", [])
    for comm in commodities:
        if not isinstance(comm.get("latestModalPrice"), (int, float)) or comm["latestModalPrice"] <= 0:
            fallback = resolve_market_price(crop=comm.get("cropId") or comm.get("commodityNormalized"), include_demo_fallback=True)
            if fallback:
                comm["demoPricePerQuintal"] = fallback["pricePerQuintal"]
                comm["priceType"] = fallback["priceType"]
                comm["isDemoFallback"] = fallback["isDemoFallback"]
                comm["priceSource"] = fallback["priceSource"]
    return api_success({
        "crops": crops,
        "mandiCommodities": commodities,
        "mandiMetadata": mandi_info.get("metadata"),
        "qualityGrades": QUALITY_GRADES,
        "storageOptions": STORAGE_OPTIONS,
    })


@crop_bp.route("/api/crops/<crop_id>", methods=["GET"])
def get_crop(crop_id: str):
    crop = get_crop_by_id(crop_id)
    if not crop:
        return api_error(f"Crop '{crop_id}' not found.", 404)
    return api_success({"crop": crop})


@crop_bp.route("/api/crops", methods=["POST"])
def add_crop():
    payload = request.get_json(silent=True)
    errors = validate_new_crop(payload)
    if errors:
        return api_error("Invalid crop data.", 400, details=errors)

    try:
        crop = create_crop(payload)
    except ValueError as exc:
        return api_error(str(exc), 409)

    return api_success({"crop": crop}, message="Crop added successfully.", status=201)


@crop_bp.route("/api/crops/details", methods=["POST"])
def submit_crop_details():
    payload = request.get_json(silent=True) or {}
    valid_ids = get_valid_crop_ids()
    errors = validate_crop_submission(payload, valid_crop_ids=valid_ids)
    cost_params, cost_errors = validate_cost_params(payload.get("costParams"))
    errors.update(cost_errors)
    if errors:
        return api_error("Please fix the highlighted crop details.", 400, details=errors)

    language = str(payload.get("language") or "en")
    sort_by = str(payload.get("preferredSort") or "netProceeds")
    use_mandi_data = payload.get("useMandiData", True) is not False
    include_all_locations = bool(payload.get("includeAllLocations", False))
    include_demo_fallback = payload.get("includeDemoFallback", True) is not False
    demo_source = str(payload.get("demoSource") or "mapped_mandis")

    try:
        comparison = compare_markets_and_summarize(
            payload,
            wait_days=0,
            save_history=False,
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

    submission_id = save_crop_submission(payload, language=language, preferred_sort=sort_by)

    best = comparison["bestMarket"]
    decision = evaluate_sell_decision(best, comparison["crop"], payload) if best else None
    rec_label = (
        f"Wait {decision['recommendedDays']} days (Est.)"
        if decision and decision["action"] == "wait"
        else ("Sell Now" if best else "No Matching Data")
    )

    saved = compare_markets_and_summarize(
        payload,
        wait_days=0,
        sort_by=sort_by,
        save_history=bool(best),
        submission_id=submission_id,
        recommendation_label=rec_label,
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

    return api_success(
        {
            "submissionId": submission_id,
            "comparisonId": saved["comparisonId"],
            "crop": saved["crop"],
            "markets": saved["markets"],
            "actualMarkets": saved.get("actualMarkets", []),
            "demoMarkets": saved.get("demoMarkets", []),
            "bestMarket": saved["bestMarket"],
            "runnerUpMarket": saved["runnerUpMarket"],
            "decision": decision,
            "summary": saved["summary"],
            "dataSourceInfo": saved.get("dataSourceInfo"),
        },
        message="Crop details saved and markets compared.",
        status=201,
    )
