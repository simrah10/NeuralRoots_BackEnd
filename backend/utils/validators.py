"""Server-side input validation matching frontend rules."""

from typing import Any

from services.calculation_service import to_quintals

VALID_UNITS = {"kg", "quintals"}
VALID_GRADES = {"A", "B", "C"}
VALID_STORAGE = {"proper", "basic", "none"}
VALID_SORTS = {"netProceeds", "distanceKm", "pricePerQuintal"}
VALID_LANGUAGES = {"en", "hi", "te", "mr", "pa", "ta"}

ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "audio/ogg",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/mp3",
    "audio/mpeg",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/aac",
    "audio/flac",
}

ALLOWED_AUDIO_EXTENSIONS = {
    ".webm",
    ".ogg",
    ".wav",
    ".mp3",
    ".mp4",
    ".m4a",
    ".aac",
    ".flac",
}


def validate_crop_submission(data: dict[str, Any], valid_crop_ids: set[str] | None = None) -> dict[str, str]:
    """Validate crop & farmer details form payload. Returns dict of field -> error message."""
    errors: dict[str, str] = {}
    if not isinstance(data, dict):
        return {"body": "Request body must be a JSON object."}

    location = str(data.get("location") or "").strip()
    if len(location) < 2:
        errors["location"] = "Please enter your village, town, or district."

    crop_id = str(data.get("cropId") or "").strip()
    if not crop_id:
        errors["cropId"] = "Please select the crop you want to sell."
    elif valid_crop_ids is not None and crop_id not in valid_crop_ids:
        errors["cropId"] = f"Unknown crop '{crop_id}'."

    unit = str(data.get("unit") or "quintals").strip()
    if unit not in VALID_UNITS:
        errors["unit"] = "Unit must be 'kg' or 'quintals'."

    raw_qty = data.get("quantity")
    try:
        qty = float(raw_qty)
    except (TypeError, ValueError):
        qty = -1

    if raw_qty is None or raw_qty == "" or qty <= 0:
        errors["quantity"] = "Enter a quantity greater than 0."
    elif unit in VALID_UNITS:
        qty_quintals = to_quintals(qty, unit)
        if qty_quintals < 0.2:
            errors["quantity"] = "Please enter at least 20 kg (0.2 quintals) for market comparison."
        elif qty_quintals > 5000:
            errors["quantity"] = "Quantity seems very large (max 5,000 quintals). Please double-check your unit."

    grade = str(data.get("qualityGrade") or "").strip()
    if grade not in VALID_GRADES:
        errors["qualityGrade"] = "Please choose a crop quality grade (A, B, or C)."

    harvest_date = str(data.get("harvestDate") or "").strip()
    if not harvest_date:
        errors["harvestDate"] = "Please select your harvest date."

    raw_wait = data.get("maxWaitDays")
    try:
        wait_days = float(raw_wait)
        if raw_wait is None or raw_wait == "" or wait_days < 0 or wait_days > 90:
            errors["maxWaitDays"] = "Wait days must be between 0 and 90."
    except (TypeError, ValueError):
        errors["maxWaitDays"] = "Wait days must be between 0 and 90."

    storage = str(data.get("storageAvailability") or "").strip()
    if storage not in VALID_STORAGE:
        errors["storageAvailability"] = "Please choose your storage availability (proper, basic, or none)."

    return errors


def validate_new_crop(data: dict[str, Any]) -> dict[str, str]:
    """Validate payload for adding a new crop type."""
    errors: dict[str, str] = {}
    if not isinstance(data, dict):
        return {"body": "Request body must be a JSON object."}

    name = str(data.get("name") or "").strip()
    if len(name) < 2:
        errors["name"] = "Crop name must be at least 2 characters."

    category = str(data.get("category") or "").strip()
    if len(category) < 2:
        errors["category"] = "Crop category is required (e.g., Grain, Vegetable, Oilseed)."

    try:
        ref_price = float(data.get("referencePricePerQuintal", 0))
        if ref_price <= 0:
            errors["referencePricePerQuintal"] = "Reference price per quintal must be greater than 0."
    except (TypeError, ValueError):
        errors["referencePricePerQuintal"] = "Reference price per quintal must be a valid number."

    return errors


def validate_simulation_payload(data: dict[str, Any]) -> dict[str, str]:
    """Validate simulator input payload."""
    errors: dict[str, str] = {}
    if not isinstance(data, dict):
        return {"body": "Request body must be a JSON object."}

    for field in ("pricePerQuintal", "quantityQuintals"):
        try:
            val = float(data.get(field))
            if val <= 0:
                errors[field] = f"{field} must be greater than 0."
        except (TypeError, ValueError):
            errors[field] = f"{field} must be a valid number."

    for field in ("transportCost", "storageCost", "spoilagePct"):
        if field in data and data[field] is not None:
            try:
                val = float(data[field])
                if val < 0:
                    errors[field] = f"{field} cannot be negative."
            except (TypeError, ValueError):
                errors[field] = f"{field} must be a valid number."

    return errors


def validate_cost_params(raw: Any) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """Validate optional farmer-supplied cost overrides for mandi comparisons."""
    if raw is None:
        return None, {}
    if not isinstance(raw, dict):
        return None, {"costParams": "costParams must be a JSON object."}

    numeric_fields = (
        "distanceKm",
        "transportBaseFee",
        "transportPerKmPerQuintal",
        "transportCost",
        "loadingPerQuintal",
        "unloadingPerQuintal",
        "storageCost",
        "marketFeeRate",
        "otherCosts",
    )
    cleaned: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for field in numeric_fields:
        if field not in raw or raw[field] is None or raw[field] == "":
            continue
        try:
            val = float(raw[field])
        except (TypeError, ValueError):
            errors[f"costParams.{field}"] = f"{field} must be a valid non-negative number."
            continue
        if val < 0:
            errors[f"costParams.{field}"] = f"{field} cannot be negative."
            continue
        if field == "marketFeeRate" and val > 0.5:
            errors["costParams.marketFeeRate"] = "marketFeeRate must be between 0 and 0.5 (e.g. 0.02 for 2%)."
            continue
        cleaned[field] = val

    if "marketDistances" in raw and raw["marketDistances"] is not None:
        if not isinstance(raw["marketDistances"], dict):
            errors["costParams.marketDistances"] = "marketDistances must be an object mapping market ID/name to km."
        else:
            dists: dict[str, float] = {}
            for k, v in raw["marketDistances"].items():
                try:
                    d = float(v)
                    if d < 0:
                        errors[f"costParams.marketDistances.{k}"] = "Distance cannot be negative."
                    else:
                        dists[str(k)] = d
                except (TypeError, ValueError):
                    errors[f"costParams.marketDistances.{k}"] = "Distance must be a valid number."
            if dists:
                cleaned["marketDistances"] = dists

    return (cleaned if not errors else None), errors


def normalize_mime_type(mime_type: str | None) -> str:
    """Strip codec parameters (e.g., 'audio/webm;codecs=opus' -> 'audio/webm')."""
    if not mime_type:
        return ""
    return mime_type.split(";")[0].strip().lower()
