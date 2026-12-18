"""Crop metadata and farmer crop-details submission routes."""

from flask import Blueprint, request

from services.calculation_service import QUALITY_GRADES, STORAGE_OPTIONS, evaluate_sell_decision
from services.market_service import (
    compare_markets_and_summarize,
    create_crop,
    get_all_crops,
    get_crop_by_id,
    save_crop_submission,
)
from utils.formatters import api_error, api_success
from utils.validators import validate_crop_submission, validate_new_crop

crop_bp = Blueprint("crops", __name__)


@crop_bp.route("/api/crops", methods=["GET"])
def list_crops():
    crops = get_all_crops()
    return api_success({
        "crops": crops,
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
    payload = request.get_json(silent=True)
    valid_ids = {c["id"] for c in get_all_crops()}
    errors = validate_crop_submission(payload, valid_crop_ids=valid_ids)
    if errors:
        return api_error("Please fix the highlighted crop details.", 400, details=errors)

    language = str(payload.get("language") or "en")
    sort_by = str(payload.get("preferredSort") or "netProceeds")

    submission_id = save_crop_submission(payload, language=language, preferred_sort=sort_by)

    comparison = compare_markets_and_summarize(payload, wait_days=0, save_history=False)
    best = comparison["bestMarket"]
    decision = evaluate_sell_decision(best, comparison["crop"], payload) if best else None
    rec_label = (
        f"Wait {decision['recommendedDays']} days (Est.)"
        if decision and decision["action"] == "wait"
        else "Sell Now"
    )

    saved = compare_markets_and_summarize(
        payload,
        wait_days=0,
        sort_by=sort_by,
        save_history=True,
        submission_id=submission_id,
        recommendation_label=rec_label,
    )

    return api_success(
        {
            "submissionId": submission_id,
            "comparisonId": saved["comparisonId"],
            "crop": saved["crop"],
            "markets": saved["markets"],
            "bestMarket": saved["bestMarket"],
            "runnerUpMarket": saved["runnerUpMarket"],
            "decision": decision,
            "summary": saved["summary"],
        },
        message="Crop details saved and markets compared.",
        status=201,
    )
