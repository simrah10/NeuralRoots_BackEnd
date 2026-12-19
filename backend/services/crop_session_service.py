"""Stateful conversational Gemini crop-intake interview service (MongoDB-backed)."""

from __future__ import annotations

import logging
import math
import os
import re
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import DatabaseConnectionError, get_db
from services.calculation_service import evaluate_sell_decision, to_quintals
from services.gemini_service import (
    GeminiServiceError,
    generate_interview_start,
    generate_interview_turn,
)
from services.mandi_import_service import clean_text, normalize_commodity, normalize_key, parse_arrival_date
from services.mandi_service import get_mandi_commodities, get_mandi_locations
from services.market_price_service import resolve_market_price
from services.market_service import (
    compare_markets_and_summarize,
    get_all_crops,
    get_valid_crop_ids,
    save_crop_submission,
)
from services.voice_service import VoiceValidationError, validate_audio_upload
from utils.validators import VALID_GRADES, VALID_LANGUAGES, VALID_STORAGE, VALID_UNITS, validate_crop_submission

logger = logging.getLogger(__name__)

SESSION_COLLECTION = "crop_interview_sessions"
IST = timezone(timedelta(hours=5, minutes=30))
_SESSION_ID_RE = re.compile(r"^[a-f0-9-]{8,64}$", re.IGNORECASE)

TTS_BCP47_MAP: dict[str, str] = {
    "en": "en-IN",
    "hi": "hi-IN",
    "te": "te-IN",
    "mr": "mr-IN",
    "pa": "pa-IN",
    "ta": "ta-IN",
}

# Exact 9-step conversational order requested for NeuralRoots Sell My Crop
INTERVIEW_STEPS: list[dict[str, Any]] = [
    {
        "number": 1,
        "id": "crop",
        "label": "Crop",
        "required": True,
        "question": "Which crop do you want to sell?",
    },
    {
        "number": 2,
        "id": "quantity",
        "label": "Quantity & Unit",
        "required": True,
        "question": "How much quantity of this crop do you have? Please include the unit (kg or quintals).",
    },
    {
        "number": 3,
        "id": "state",
        "label": "State",
        "required": True,
        "question": "Which state is your farm located in?",
    },
    {
        "number": 4,
        "id": "district",
        "label": "District",
        "required": True,
        "question": "Which district is your farm in?",
    },
    {
        "number": 5,
        "id": "market",
        "label": "Preferred Mandi",
        "required": False,
        "question": "Which mandi or nearest market is convenient for you? (Optional — you can skip.)",
    },
    {
        "number": 6,
        "id": "harvestStatus",
        "label": "Harvest Status",
        "required": True,
        "question": "Is your crop harvested and ready to sell, or is it still growing?",
    },
    {
        "number": 7,
        "id": "sellTimeline",
        "label": "Selling Timeline",
        "required": True,
        "question": "When do you plan to sell your crop?",
    },
    {
        "number": 8,
        "id": "storageAvailability",
        "label": "Storage",
        "required": True,
        "question": "Do you have storage facilities if you decide to wait before selling?",
    },
    {
        "number": 9,
        "id": "varietyOrGrade",
        "label": "Variety / Grade",
        "required": False,
        "question": "Do you know your crop variety or grade? (Optional — you can skip.)",
    },
]

# Regional synonyms mapped strictly to real canonical crop IDs
_REGIONAL_CROP_ALIASES: dict[str, str] = {
    "paddy": "rice",
    "dhan": "rice",
    "rice": "rice",
    "rice (paddy)": "rice",
    "vari": "rice",
    "వరి": "rice",
    "धान": "rice",
    "चावल": "rice",
    "chawal": "rice",
    "wheat": "wheat",
    "gehun": "wheat",
    "gehu": "wheat",
    "godhuma": "wheat",
    "గోధుమ": "wheat",
    "గోధుమలు": "wheat",
    "गेहूं": "wheat",
    "गेहूँ": "wheat",
    "tomato": "tomato",
    "tamatar": "tomato",
    "టమాట": "tomato",
    "టమాటో": "tomato",
    "టమాటాలు": "tomato",
    "टमाटर": "tomato",
    "onion": "onion",
    "pyaz": "onion",
    "ullipaya": "onion",
    "ఉల్లి": "onion",
    "ఉల్లిపాయ": "onion",
    "ఉల్లిపాయలు": "onion",
    "प्याज": "onion",
    "प्याज़": "onion",
    "potato": "potato",
    "aloo": "potato",
    "bangaladumpa": "potato",
    "బంగాళదుంప": "potato",
    "బంగాళాదుంప": "potato",
    "आलू": "potato",
    "soybean": "soybean",
    "soyabean": "soybean",
    "సోయాబీన్": "soybean",
    "सोयाबीन": "soybean",
    "cotton": "cotton",
    "kapas": "cotton",
    "patti": "cotton",
    "పత్తి": "cotton",
    "कपास": "cotton",
    "bengal gram": "bengal-gram",
    "chana": "bengal-gram",
    "senagalu": "bengal-gram",
    "శనగలు": "bengal-gram",
    "चना": "bengal-gram",
    "groundnut": "groundnut",
    "moongfali": "groundnut",
    "verusenaga": "groundnut",
    "వేరుశెనగ": "groundnut",
    "मूंगफली": "groundnut",
    "groundnut seed": "groundnut-seed",
    "bajra": "bajra",
    "pearl millet": "bajra",
    "sajjalu": "bajra",
    "సజ్జలు": "bajra",
    "बाजरा": "bajra",
    "radish": "radish",
    "raddish": "radish",
    "mooli": "radish",
    "ముల్లంగి": "radish",
    "मूली": "radish",
    "carrot": "carrot",
    "gajar": "carrot",
    "గాజర్": "carrot",
    "गाजर": "carrot",
    "cauliflower": "cauliflower",
    "gobhi": "cauliflower",
    "फूलगोभी": "cauliflower",
    "apple": "apple",
    "seb": "apple",
    "సేబు": "apple",
    "सेब": "apple",
    "banana": "banana",
    "kela": "banana",
    "అరటి": "banana",
    "केला": "banana",
    "turnip": "turnip",
    "shalgam": "turnip",
    "शलजम": "turnip",
    "field pea": "field-pea",
    "matar": "field-pea",
    "मटर": "field-pea",
}

_EMPTY_FIELDS: dict[str, Any] = {
    "cropId": None,
    "cropName": None,
    "quantity": None,
    "unit": None,
    "originalUnit": None,
    "state": None,
    "district": None,
    "market": None,
    "harvestStatus": None,
    "harvestDate": None,
    "sellTimeline": None,
    "maxWaitDays": None,
    "storageAvailability": None,
    "variety": None,
    "gradeLabel": None,
    "qualityGrade": None,
}


def _today_ist_iso() -> str:
    return datetime.now(IST).date().isoformat()


def _validate_session_id(session_id: str) -> str:
    cleaned = clean_text(session_id)
    if not _SESSION_ID_RE.match(cleaned):
        raise ValueError("Invalid sessionId format.")
    return cleaned


def _build_crop_catalog(db=None) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Build catalog list for Gemini + lookup map of valid cropId -> canonical display name."""
    catalog: list[dict[str, str]] = []
    valid_map: dict[str, str] = {}

    for crop in get_all_crops(db=db):
        cid = crop["id"]
        name = crop["name"]
        valid_map[cid] = name
        catalog.append({"cropId": cid, "name": name, "source": "reference"})

    try:
        mandi_data = get_mandi_commodities(db=db)
        for item in mandi_data.get("commodities", []):
            cid = item.get("cropId")
            norm_name = item.get("commodityNormalized") or item.get("commodity")
            if cid and cid not in valid_map:
                valid_map[cid] = norm_name
                catalog.append({"cropId": cid, "name": norm_name, "source": "agmarknet_mandi"})
    except DatabaseConnectionError:
        pass

    return catalog, valid_map


def _resolve_crop_match(
    raw_crop_id: Any,
    raw_crop_name: Any,
    valid_map: dict[str, str],
) -> tuple[Optional[str], Optional[str]]:
    """Resolve Gemini's extracted crop against the actual database catalog (never invent IDs)."""
    cand_id = normalize_key(raw_crop_id)
    cand_name = clean_text(raw_crop_name)

    if cand_id and cand_id in valid_map:
        return cand_id, valid_map[cand_id]

    for probe in (cand_id, normalize_key(cand_name)):
        if not probe:
            continue
        if probe in valid_map:
            return probe, valid_map[probe]
        if probe in _REGIONAL_CROP_ALIASES and _REGIONAL_CROP_ALIASES[probe] in valid_map:
            mapped = _REGIONAL_CROP_ALIASES[probe]
            return mapped, valid_map[mapped]
        for valid_id, display in valid_map.items():
            if probe == normalize_key(display):
                return valid_id, display
        norm_disp, norm_id = normalize_commodity(probe)
        if norm_id in valid_map:
            return norm_id, valid_map[norm_id]
        if normalize_key(norm_disp) in _REGIONAL_CROP_ALIASES:
            mapped = _REGIONAL_CROP_ALIASES[normalize_key(norm_disp)]
            if mapped in valid_map:
                return mapped, valid_map[mapped]

    return None, cand_name or None


def _is_step_complete(step_id: str, fields: dict[str, Any], skipped_optional: set[str]) -> bool:
    if step_id == "crop":
        return bool(fields.get("cropId"))
    if step_id == "quantity":
        qty = fields.get("quantity")
        unit = fields.get("unit")
        if not isinstance(qty, (int, float)) or qty <= 0 or unit not in VALID_UNITS:
            return False
        q_quintals = to_quintals(qty, unit)
        return 0.2 <= q_quintals <= 5000.0
    if step_id == "state":
        return bool(fields.get("state"))
    if step_id == "district":
        return bool(fields.get("district"))
    if step_id == "market":
        return bool(fields.get("market")) or "market" in skipped_optional
    if step_id == "harvestStatus":
        return fields.get("harvestStatus") in ("harvested", "still_growing")
    if step_id == "sellTimeline":
        mwd = fields.get("maxWaitDays")
        return isinstance(mwd, (int, float)) and 0 <= float(mwd) <= 90
    if step_id == "storageAvailability":
        return fields.get("storageAvailability") in VALID_STORAGE
    if step_id == "varietyOrGrade":
        return (
            bool(fields.get("variety"))
            or bool(fields.get("gradeLabel"))
            or fields.get("qualityGrade") in VALID_GRADES
            or "varietyOrGrade" in skipped_optional
        )
    return False


def _compute_progress(fields: dict[str, Any], skipped_optional_list: list[str]) -> dict[str, Any]:
    skipped = set(skipped_optional_list)
    completed: list[str] = []
    missing_required: list[str] = []
    missing_optional: list[str] = []

    for step in INTERVIEW_STEPS:
        sid = step["id"]
        if _is_step_complete(sid, fields, skipped):
            completed.append(sid)
        elif step["required"]:
            missing_required.append(sid)
        else:
            missing_optional.append(sid)

    next_step_obj = None
    for step in INTERVIEW_STEPS:
        if step["id"] not in completed:
            next_step_obj = step
            break

    total_steps = len(INTERVIEW_STEPS)
    completed_count = len(completed)
    current_number = next_step_obj["number"] if next_step_obj else total_steps
    progress_label = (
        f"Question {current_number} of {total_steps}"
        if next_step_obj
        else "All 9 questions reviewed — ready to confirm"
    )

    return {
        "totalSteps": total_steps,
        "completedCount": completed_count,
        "currentQuestionNumber": current_number,
        "completedSteps": completed,
        "missingRequiredFields": missing_required,
        "missingOptionalFields": missing_optional,
        "nextStep": next_step_obj,
        "progressLabel": progress_label,
        "percentComplete": round((completed_count / total_steps) * 100),
        "allStepsAddressed": next_step_obj is None,
    }


def _compose_location(fields: dict[str, Any]) -> str:
    parts = []
    if fields.get("market"):
        parts.append(str(fields["market"]).strip())
    if fields.get("district"):
        parts.append(str(fields["district"]).strip())
    if fields.get("state"):
        parts.append(str(fields["state"]).strip())
    return ", ".join(parts)


def _build_form_fields(fields: dict[str, Any], skipped_optional: list[str]) -> dict[str, Any]:
    """Map collected session fields directly to the existing Sell My Crop form shape."""
    location = _compose_location(fields)
    return {
        "cropId": fields.get("cropId") or "",
        "cropName": fields.get("cropName") or "",
        "quantity": fields.get("quantity") if fields.get("quantity") is not None else "",
        "unit": fields.get("unit") or "",
        "state": fields.get("state") or "",
        "district": fields.get("district") or "",
        "market": fields.get("market") or "",
        "location": location,
        "harvestStatus": fields.get("harvestStatus") or "",
        "harvestDate": fields.get("harvestDate") or "",
        "sellTimeline": fields.get("sellTimeline") or "",
        "maxWaitDays": fields.get("maxWaitDays") if fields.get("maxWaitDays") is not None else "",
        "storageAvailability": fields.get("storageAvailability") or "",
        "variety": fields.get("variety") or "",
        "gradeLabel": fields.get("gradeLabel") or "",
        "qualityGrade": fields.get("qualityGrade") or "",
        "optionalFieldsSkipped": list(skipped_optional),
    }


def _build_submission_payload(fields: dict[str, Any]) -> dict[str, Any]:
    """Build payload compatible with POST /api/crops/details & POST /api/markets/compare.

    Missing values are kept as None/empty string (NEVER silently fabricated).
    """
    missing_for_submission: list[str] = []
    location = _compose_location(fields)
    if not location:
        missing_for_submission.append("location")
    if not fields.get("cropId"):
        missing_for_submission.append("cropId")
    if fields.get("quantity") is None or fields.get("unit") not in VALID_UNITS:
        missing_for_submission.append("quantity")
    if not fields.get("harvestDate"):
        missing_for_submission.append("harvestDate")
    if fields.get("maxWaitDays") is None:
        missing_for_submission.append("maxWaitDays")
    if fields.get("storageAvailability") not in VALID_STORAGE:
        missing_for_submission.append("storageAvailability")
    if fields.get("qualityGrade") not in VALID_GRADES:
        missing_for_submission.append("qualityGrade")

    payload = {
        "cropId": fields.get("cropId") or "",
        "location": location,
        "state": fields.get("state") or None,
        "district": fields.get("district") or None,
        "market": fields.get("market") or None,
        "quantity": fields.get("quantity"),
        "unit": fields.get("unit") or "",
        "qualityGrade": fields.get("qualityGrade") or "",
        "variety": fields.get("variety") or None,
        "gradeLabel": fields.get("gradeLabel") or None,
        "harvestDate": fields.get("harvestDate") or "",
        "maxWaitDays": int(fields["maxWaitDays"]) if fields.get("maxWaitDays") is not None else None,
        "storageAvailability": fields.get("storageAvailability") or "",
    }
    return {
        "payload": payload,
        "missingForSubmission": missing_for_submission,
        "isDirectlySubmittable": len(missing_for_submission) == 0,
    }


def _build_tts(text: str, language: str) -> dict[str, Any]:
    return {
        "text": text,
        "language": language,
        "bcp47": TTS_BCP47_MAP.get(language, "en-IN"),
        "shouldSpeak": True,
    }


def _get_suggested_markets(fields: dict[str, Any], db=None) -> list[str]:
    if not fields.get("state") and not fields.get("district"):
        return []
    try:
        locs = get_mandi_locations(
            state=fields.get("state"),
            district=fields.get("district"),
            crop=fields.get("cropId"),
            db=db,
        )
        return [m["market"] for m in locs.get("markets", [])[:8] if m.get("market")]
    except DatabaseConnectionError:
        return []


def _apply_validated_extractions(
    fields: dict[str, Any],
    field_sources: dict[str, str],
    skipped_optional: list[str],
    extracted: dict[str, Any],
    correction_fields: list[str],
    skipped_from_turn: list[str],
    valid_map: dict[str, str],
    source_tag: str = "gemini",
) -> tuple[list[str], list[str]]:
    """Merge Gemini-extracted or manual fields with strict validation (never invent values)."""
    updated_keys: list[str] = []
    feedback: list[str] = []
    corrections_set = {normalize_key(c) for c in correction_fields}
    manual_protected = {k for k, v in field_sources.items() if v == "manual"}

    def can_update(key: str) -> bool:
        if source_tag == "manual":
            return True
        if key in manual_protected and normalize_key(key) not in corrections_set:
            return False
        return True

    # 1. Crop
    raw_cid = extracted.get("cropId")
    raw_cname = extracted.get("cropName")
    if (raw_cid or raw_cname) and (can_update("cropId") or can_update("cropName")):
        resolved_id, resolved_name = _resolve_crop_match(raw_cid, raw_cname, valid_map)
        if resolved_id:
            fields["cropId"] = resolved_id
            fields["cropName"] = resolved_name
            field_sources["cropId"] = source_tag
            field_sources["cropName"] = source_tag
            updated_keys.extend(["cropId", "cropName"])
        elif resolved_name:
            fields["cropName"] = resolved_name
            fields["cropId"] = None
            field_sources["cropName"] = source_tag
            feedback.append(
                f"Crop '{resolved_name}' is not in the NeuralRoots/AGMARKNET catalog yet. Ask the farmer to clarify or pick from supported crops."
            )

    # 2. Quantity + Unit (never invent unit!)
    raw_qty = extracted.get("quantity")
    raw_unit = extracted.get("unit")
    raw_orig_unit = extracted.get("originalUnit")
    if raw_orig_unit and can_update("originalUnit"):
        fields["originalUnit"] = clean_text(raw_orig_unit)

    if raw_qty is not None and raw_qty != "" and can_update("quantity"):
        try:
            qty_val = float(raw_qty)
            if math.isnan(qty_val) or math.isinf(qty_val) or qty_val <= 0:
                feedback.append("Quantity must be greater than 0.")
            else:
                fields["quantity"] = round(qty_val, 3) if qty_val % 1 else int(qty_val)
                field_sources["quantity"] = source_tag
                updated_keys.append("quantity")
        except (TypeError, ValueError):
            feedback.append("Quantity could not be understood as a number.")

    if raw_unit is not None and raw_unit != "" and can_update("unit"):
        norm_unit = normalize_key(raw_unit)
        if norm_unit in ("kg", "kgs", "kilogram", "kilograms", "kilo", "kilos"):
            norm_unit = "kg"
        elif norm_unit in ("quintal", "quintals", "qtl", "qtls", "q"):
            norm_unit = "quintals"
        if norm_unit in VALID_UNITS:
            fields["unit"] = norm_unit
            field_sources["unit"] = source_tag
            updated_keys.append("unit")
        else:
            feedback.append(f"Unsupported unit '{raw_unit}'. Ask the farmer to express quantity in kg or quintals.")

    if fields.get("quantity") is not None and fields.get("unit") not in VALID_UNITS:
        orig_note = f" (spoken as '{fields['originalUnit']}')" if fields.get("originalUnit") else ""
        feedback.append(f"Quantity {fields['quantity']}{orig_note} is missing a valid unit (kg or quintals). Ask for the unit before moving on.")
    elif fields.get("quantity") is not None and fields.get("unit") in VALID_UNITS:
        q_quintals = to_quintals(fields["quantity"], fields["unit"])
        if q_quintals < 0.2:
            feedback.append("Quantity must be at least 20 kg (0.2 quintals) for market comparison.")
        elif q_quintals > 5000:
            feedback.append("Quantity exceeds 5,000 quintals limit. Ask the farmer to double-check.")

    # 3, 4, 5. State, District, Market
    for key in ("state", "district", "market"):
        val = extracted.get(key)
        if val is not None and clean_text(val) and can_update(key):
            fields[key] = clean_text(val)
            field_sources[key] = source_tag
            updated_keys.append(key)
            if key == "market" and "market" in skipped_optional:
                skipped_optional.remove("market")

    # 6. Harvest Status + optional explicit Harvest Date
    hs = extracted.get("harvestStatus")
    if hs is not None and clean_text(hs) and can_update("harvestStatus"):
        norm_hs = normalize_key(hs).replace(" ", "_").replace("-", "_")
        if norm_hs in ("harvested", "ready", "ready_to_sell"):
            fields["harvestStatus"] = "harvested"
            field_sources["harvestStatus"] = source_tag
            updated_keys.append("harvestStatus")
        elif norm_hs in ("still_growing", "growing", "unharvested", "not_harvested"):
            fields["harvestStatus"] = "still_growing"
            field_sources["harvestStatus"] = source_tag
            updated_keys.append("harvestStatus")
        else:
            feedback.append("Ask clearly whether the crop is already harvested or still growing.")

    hd = extracted.get("harvestDate")
    if hd is not None and clean_text(hd) and can_update("harvestDate"):
        parsed_hd = parse_arrival_date(hd)
        if parsed_hd:
            fields["harvestDate"] = parsed_hd[0]
            field_sources["harvestDate"] = source_tag
            updated_keys.append("harvestDate")
        else:
            feedback.append(f"Harvest date '{hd}' could not be parsed.")

    # 7. Sell Timeline + maxWaitDays
    stl = extracted.get("sellTimeline")
    if stl is not None and clean_text(stl) and can_update("sellTimeline"):
        fields["sellTimeline"] = clean_text(stl)
        field_sources["sellTimeline"] = source_tag
        updated_keys.append("sellTimeline")

    mwd = extracted.get("maxWaitDays")
    if mwd is not None and mwd != "" and can_update("maxWaitDays"):
        try:
            mwd_val = int(round(float(mwd)))
            if 0 <= mwd_val <= 90:
                fields["maxWaitDays"] = mwd_val
                field_sources["maxWaitDays"] = source_tag
                updated_keys.append("maxWaitDays")
            else:
                feedback.append("Wait days must be between 0 and 90 days.")
        except (TypeError, ValueError):
            feedback.append("Could not determine how many days the farmer can wait to sell.")

    # 8. Storage Availability
    storage = extracted.get("storageAvailability")
    if storage is not None and clean_text(storage) and can_update("storageAvailability"):
        norm_st = normalize_key(storage)
        if norm_st in ("proper", "cold", "cold_storage", "warehouse", "godown"):
            fields["storageAvailability"] = "proper"
            field_sources["storageAvailability"] = source_tag
            updated_keys.append("storageAvailability")
        elif norm_st in ("basic", "home", "shed", "covered"):
            fields["storageAvailability"] = "basic"
            field_sources["storageAvailability"] = source_tag
            updated_keys.append("storageAvailability")
        elif norm_st in ("none", "no", "open", "no_storage"):
            fields["storageAvailability"] = "none"
            field_sources["storageAvailability"] = source_tag
            updated_keys.append("storageAvailability")
        else:
            feedback.append("Ask whether they have proper/cold storage, basic home storage, or no storage.")

    # 9. Optional Variety / Grade
    for key in ("variety", "gradeLabel"):
        val = extracted.get(key)
        if val is not None and clean_text(val) and can_update(key):
            fields[key] = clean_text(val)
            field_sources[key] = source_tag
            updated_keys.append(key)
            if "varietyOrGrade" in skipped_optional:
                skipped_optional.remove("varietyOrGrade")

    qg = extracted.get("qualityGrade")
    if qg is not None and clean_text(qg) and can_update("qualityGrade"):
        norm_qg = clean_text(qg).upper()
        if norm_qg in VALID_GRADES:
            fields["qualityGrade"] = norm_qg
            field_sources["qualityGrade"] = source_tag
            updated_keys.append("qualityGrade")
            if "varietyOrGrade" in skipped_optional:
                skipped_optional.remove("varietyOrGrade")

    # Handle explicit optional skips
    for opt in skipped_from_turn:
        if opt == "market" and not fields.get("market") and "market" not in skipped_optional:
            skipped_optional.append("market")
        if opt == "varietyOrGrade" and not (
            fields.get("variety") or fields.get("gradeLabel") or fields.get("qualityGrade")
        ) and "varietyOrGrade" not in skipped_optional:
            skipped_optional.append("varietyOrGrade")

    return list(dict.fromkeys(updated_keys)), feedback


def _get_market_price_preview(fields: dict[str, Any], db=None) -> Optional[dict[str, Any]]:
    """Resolve grounded market price preview (AGMARKNET -> MongoDB -> DEMO fallback)."""
    crop_probe = fields.get("cropId") or fields.get("cropName")
    if not crop_probe:
        return None
    try:
        return resolve_market_price(
            crop=str(crop_probe),
            variety=fields.get("variety"),
            state=fields.get("state"),
            district=fields.get("district"),
            market=fields.get("market"),
            include_demo_fallback=True,
            db=db,
        )
    except Exception:
        return None


def _serialize_session(doc: dict[str, Any], db=None) -> dict[str, Any]:
    fields = doc.get("collectedFields") or dict(_EMPTY_FIELDS)
    skipped = list(doc.get("skippedOptionalFields") or [])
    progress = _compute_progress(fields, skipped)
    form_fields = _build_form_fields(fields, skipped)
    submission_info = _build_submission_payload(fields)
    messages = doc.get("messages") or []
    last_assistant = next((m for m in reversed(messages) if m.get("role") == "assistant"), None)
    language = doc.get("language") or "en"
    tts = _build_tts(last_assistant.get("speechText") or last_assistant.get("text", ""), language) if last_assistant else None
    market_price_preview = _get_market_price_preview(fields, db=db)

    return {
        "sessionId": doc["sessionId"],
        "language": language,
        "status": doc.get("status", "collecting"),
        "collectedFields": fields,
        "fieldSources": doc.get("fieldSources") or {},
        "skippedOptionalFields": skipped,
        "formFields": form_fields,
        "submission": submission_info,
        "progress": progress,
        "marketPricePreview": market_price_preview,
        "suggestedMarkets": _get_suggested_markets(fields, db=db),
        "messages": messages,
        "lastReply": last_assistant,
        "tts": tts,
        "readyToSubmit": doc.get("status") == "confirmed",
        "submissionId": doc.get("submissionId"),
        "comparisonId": doc.get("comparisonId"),
        "createdAt": doc["createdAt"].isoformat() if isinstance(doc.get("createdAt"), datetime) else doc.get("createdAt"),
        "updatedAt": doc["updatedAt"].isoformat() if isinstance(doc.get("updatedAt"), datetime) else doc.get("updatedAt"),
    }


def start_crop_session(
    language: str = "en",
    initial_form_data: Optional[dict[str, Any]] = None,
    db=None,
) -> dict[str, Any]:
    """Start a new Gemini-led conversational Sell My Crop interview session."""
    lang = clean_text(language).lower() or "en"
    if lang not in VALID_LANGUAGES:
        lang = "en"

    target_db = db if db is not None else get_db()
    crop_catalog, valid_map = _build_crop_catalog(db=target_db)

    fields = dict(_EMPTY_FIELDS)
    field_sources: dict[str, str] = {}
    skipped_optional: list[str] = []

    if isinstance(initial_form_data, dict) and initial_form_data:
        _apply_validated_extractions(
            fields=fields,
            field_sources=field_sources,
            skipped_optional=skipped_optional,
            extracted=initial_form_data,
            correction_fields=[],
            skipped_from_turn=[],
            valid_map=valid_map,
            source_tag="manual",
        )

    progress = _compute_progress(fields, skipped_optional)
    status = "confirming" if progress["allStepsAddressed"] else "collecting"

    # Real Gemini call (raises GeminiServiceError if unavailable — never fake/hardcoded!)
    ai_start = generate_interview_start(
        language=lang,
        interview_steps=INTERVIEW_STEPS,
        collected_fields=fields,
        next_step=progress["nextStep"],
        crop_catalog=crop_catalog,
        today_iso=_today_ist_iso(),
    )

    now = datetime.now(timezone.utc)
    session_id = str(uuid.uuid4())
    assistant_msg = {
        "id": str(uuid.uuid4()),
        "role": "assistant",
        "text": ai_start["reply"],
        "speechText": ai_start["speechText"],
        "askedStep": ai_start["askedStep"],
        "language": lang,
        "timestamp": now.isoformat(),
    }

    doc: dict[str, Any] = {
        "sessionId": session_id,
        "language": lang,
        "status": status,
        "collectedFields": fields,
        "fieldSources": field_sources,
        "skippedOptionalFields": skipped_optional,
        "messages": [assistant_msg],
        "validationFeedback": [],
        "submissionId": None,
        "comparisonId": None,
        "model": ai_start["model"],
        "createdAt": now,
        "updatedAt": now,
    }

    try:
        target_db[SESSION_COLLECTION].insert_one(doc)
    except PyMongoError as exc:
        logger.error("MongoDB error creating crop interview session: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    return _serialize_session(doc, db=target_db)


def get_crop_session(session_id: str, db=None) -> Optional[dict[str, Any]]:
    sid = _validate_session_id(session_id)
    try:
        target_db = db if db is not None else get_db()
        doc = target_db[SESSION_COLLECTION].find_one({"sessionId": sid})
        return _serialize_session(doc, db=target_db) if doc else None
    except PyMongoError as exc:
        logger.error("MongoDB error reading crop interview session: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_repeat_prompt(session_id: str, db=None) -> Optional[dict[str, Any]]:
    """Return the latest question and TTS text without calling Gemini or advancing state."""
    session = get_crop_session(session_id, db=db)
    if not session:
        return None
    return {
        "sessionId": session["sessionId"],
        "language": session["language"],
        "status": session["status"],
        "progress": session["progress"],
        "message": session["lastReply"],
        "tts": session["tts"],
    }


def _read_audio_via_temp_file(audio_bytes: bytes, filename: Optional[str], mime_type: Optional[str]) -> tuple[bytes, str]:
    norm_mime = validate_audio_upload(filename, mime_type, len(audio_bytes))
    temp_path: Optional[str] = None
    try:
        ext = Path(filename or "").suffix.lower() or ".webm"
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(audio_bytes)
            temp_path = tmp.name
        with open(temp_path, "rb") as fh:
            return fh.read(), norm_mime
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.warning("Failed to remove temporary interview audio file: %s", temp_path)


def send_crop_session_message(
    session_id: str,
    user_text: Optional[str] = None,
    language: Optional[str] = None,
    audio_bytes: Optional[bytes] = None,
    audio_filename: Optional[str] = None,
    audio_mime_type: Optional[str] = None,
    db=None,
) -> dict[str, Any]:
    """Process one farmer text or voice answer through Gemini and update session state."""
    sid = _validate_session_id(session_id)
    target_db = db if db is not None else get_db()

    try:
        doc = target_db[SESSION_COLLECTION].find_one({"sessionId": sid})
    except PyMongoError as exc:
        logger.error("MongoDB error loading crop interview session: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    if not doc:
        raise LookupError(f"Crop interview session '{sid}' not found.")
    if doc.get("status") == "submitted":
        raise ValueError("This session has already been submitted. Start a new session to enter another crop.")

    cleaned_text = clean_text(user_text) if user_text else ""
    has_audio = audio_bytes is not None
    if not has_audio and not cleaned_text:
        raise ValueError("Please provide a text message or voice audio recording.")

    payload_bytes: Optional[bytes] = None
    norm_mime: Optional[str] = None
    if has_audio:
        payload_bytes, norm_mime = _read_audio_via_temp_file(audio_bytes or b"", audio_filename, audio_mime_type)

    lang = clean_text(language).lower() if language else (doc.get("language") or "en")
    if lang not in VALID_LANGUAGES:
        lang = doc.get("language") or "en"

    fields = dict(doc.get("collectedFields") or _EMPTY_FIELDS)
    field_sources = dict(doc.get("fieldSources") or {})
    skipped_optional = list(doc.get("skippedOptionalFields") or [])
    messages = list(doc.get("messages") or [])
    prev_progress = _compute_progress(fields, skipped_optional)
    crop_catalog, valid_map = _build_crop_catalog(db=target_db)
    suggested_markets = _get_suggested_markets(fields, db=target_db)
    market_price_preview = _get_market_price_preview(fields, db=target_db)
    manual_fields = [k for k, v in field_sources.items() if v == "manual"]

    # Real Gemini call (never mocked or hardcoded)
    ai_turn = generate_interview_turn(
        language=lang,
        status=doc.get("status", "collecting"),
        interview_steps=INTERVIEW_STEPS,
        collected_fields=fields,
        manual_fields=manual_fields,
        skipped_optional_fields=skipped_optional,
        missing_required_fields=prev_progress["missingRequiredFields"],
        missing_optional_fields=prev_progress["missingOptionalFields"],
        conversation_history=[{"role": m["role"], "text": m["text"]} for m in messages],
        crop_catalog=crop_catalog,
        suggested_markets=suggested_markets,
        today_iso=_today_ist_iso(),
        user_text=cleaned_text or None,
        audio_bytes=payload_bytes,
        audio_mime_type=norm_mime,
        validation_feedback=doc.get("validationFeedback") or [],
        market_price_preview=market_price_preview,
    )

    updated_keys, validation_feedback = _apply_validated_extractions(
        fields=fields,
        field_sources=field_sources,
        skipped_optional=skipped_optional,
        extracted=ai_turn["extractedFields"],
        correction_fields=ai_turn["correctionFields"],
        skipped_from_turn=ai_turn["skippedOptionalFields"],
        valid_map=valid_map,
        source_tag="gemini",
    )

    new_progress = _compute_progress(fields, skipped_optional)
    prev_status = doc.get("status", "collecting")
    confirm_intent = ai_turn["confirmationIntent"]

    if confirm_intent == "cancel":
        new_status = "cancelled"
    elif confirm_intent == "confirm" and prev_status in ("confirming", "confirmed") and not new_progress["missingRequiredFields"]:
        new_status = "confirmed"
    elif new_progress["allStepsAddressed"]:
        new_status = "confirming"
    else:
        new_status = "collecting"

    now = datetime.now(timezone.utc)
    user_display_text = ai_turn["transcript"] or cleaned_text or "(Voice answer)"
    user_msg = {
        "id": str(uuid.uuid4()),
        "role": "user",
        "text": user_display_text,
        "inputMode": "voice" if has_audio else "text",
        "detectedLanguage": ai_turn["detectedLanguage"],
        "extractedFields": updated_keys,
        "timestamp": now.isoformat(),
    }
    assistant_msg = {
        "id": str(uuid.uuid4()),
        "role": "assistant",
        "text": ai_turn["reply"],
        "speechText": ai_turn["speechText"],
        "askedStep": "confirm" if new_status == "confirming" else ai_turn["askedStep"],
        "needsClarification": ai_turn["needsClarification"],
        "language": lang,
        "timestamp": now.isoformat(),
    }
    messages.extend([user_msg, assistant_msg])

    update_doc = {
        "language": lang,
        "status": new_status,
        "collectedFields": fields,
        "fieldSources": field_sources,
        "skippedOptionalFields": skipped_optional,
        "messages": messages,
        "validationFeedback": validation_feedback,
        "model": ai_turn["model"],
        "updatedAt": now,
    }
    try:
        target_db[SESSION_COLLECTION].update_one({"sessionId": sid}, {"$set": update_doc})
    except PyMongoError as exc:
        logger.error("MongoDB error updating crop interview session: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    doc.update(update_doc)
    serialized = _serialize_session(doc, db=target_db)
    serialized["turnResult"] = {
        "transcript": user_display_text,
        "inputMode": "voice" if has_audio else "text",
        "detectedLanguage": ai_turn["detectedLanguage"],
        "updatedFields": updated_keys,
        "correctionFields": ai_turn["correctionFields"],
        "needsClarification": ai_turn["needsClarification"],
        "confirmationIntent": confirm_intent,
        "validationFeedback": validation_feedback,
    }
    return serialized


def update_crop_session_manual_fields(
    session_id: str,
    manual_updates: dict[str, Any],
    clear_fields: Optional[list[str]] = None,
    db=None,
) -> dict[str, Any]:
    """Sync manual edits made directly in the Sell My Crop form into session state."""
    sid = _validate_session_id(session_id)
    clear_list = [clean_text(f) for f in (clear_fields or []) if clean_text(f)]
    if (not isinstance(manual_updates, dict) or not manual_updates) and not clear_list:
        raise ValueError("Provide at least one field to update or clear.")

    target_db = db if db is not None else get_db()
    try:
        doc = target_db[SESSION_COLLECTION].find_one({"sessionId": sid})
    except PyMongoError as exc:
        logger.error("MongoDB error loading session for manual edit: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    if not doc:
        raise LookupError(f"Crop interview session '{sid}' not found.")

    fields = dict(doc.get("collectedFields") or _EMPTY_FIELDS)
    field_sources = dict(doc.get("fieldSources") or {})
    skipped_optional = list(doc.get("skippedOptionalFields") or [])
    _catalog, valid_map = _build_crop_catalog(db=target_db)

    cleared_keys: list[str] = []
    for key in clear_list:
        if key in _EMPTY_FIELDS:
            fields[key] = None
            field_sources.pop(key, None)
            cleared_keys.append(key)
            if key == "cropId":
                fields["cropName"] = None
                field_sources.pop("cropName", None)

    updated_keys: list[str] = []
    validation_feedback: list[str] = []
    if isinstance(manual_updates, dict) and manual_updates:
        updated_keys, validation_feedback = _apply_validated_extractions(
            fields=fields,
            field_sources=field_sources,
            skipped_optional=skipped_optional,
            extracted=manual_updates,
            correction_fields=list(manual_updates.keys()),
            skipped_from_turn=[],
            valid_map=valid_map,
            source_tag="manual",
        )

    progress = _compute_progress(fields, skipped_optional)
    status = doc.get("status", "collecting")
    if status not in ("submitted", "cancelled"):
        status = "confirming" if progress["allStepsAddressed"] else "collecting"

    now = datetime.now(timezone.utc)
    update_doc = {
        "collectedFields": fields,
        "fieldSources": field_sources,
        "skippedOptionalFields": skipped_optional,
        "validationFeedback": validation_feedback,
        "status": status,
        "updatedAt": now,
    }
    try:
        target_db[SESSION_COLLECTION].update_one({"sessionId": sid}, {"$set": update_doc})
    except PyMongoError as exc:
        logger.error("MongoDB error saving manual session edit: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    doc.update(update_doc)
    serialized = _serialize_session(doc, db=target_db)
    serialized["updatedFields"] = list(dict.fromkeys([*updated_keys, *cleared_keys]))
    serialized["validationFeedback"] = validation_feedback
    return serialized


def confirm_and_submit_crop_session(
    session_id: str,
    confirmed: bool = False,
    overrides: Optional[dict[str, Any]] = None,
    language: Optional[str] = None,
    sort_by: str = "netProceeds",
    db=None,
) -> dict[str, Any]:
    """Transfer confirmed session details into the existing Sell My Crop submission workflow."""
    sid = _validate_session_id(session_id)
    target_db = db if db is not None else get_db()

    try:
        doc = target_db[SESSION_COLLECTION].find_one({"sessionId": sid})
    except PyMongoError as exc:
        logger.error("MongoDB error loading session for confirm: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    if not doc:
        raise LookupError(f"Crop interview session '{sid}' not found.")

    if doc.get("status") == "submitted":
        return {
            "submitted": False,
            "alreadySubmitted": True,
            "sessionId": sid,
            "submissionId": doc.get("submissionId"),
            "comparisonId": doc.get("comparisonId"),
            "session": _serialize_session(doc, db=target_db),
        }

    if not confirmed and doc.get("status") != "confirmed":
        raise ValueError("Farmer confirmation is required before submitting crop details.")

    fields = dict(doc.get("collectedFields") or _EMPTY_FIELDS)
    field_sources = dict(doc.get("fieldSources") or {})
    skipped_optional = list(doc.get("skippedOptionalFields") or [])

    if isinstance(overrides, dict) and overrides:
        _catalog, valid_map = _build_crop_catalog(db=target_db)
        _apply_validated_extractions(
            fields=fields,
            field_sources=field_sources,
            skipped_optional=skipped_optional,
            extracted=overrides,
            correction_fields=list(overrides.keys()),
            skipped_from_turn=[],
            valid_map=valid_map,
            source_tag="manual",
        )

    sub_info = _build_submission_payload(fields)
    payload = sub_info["payload"]
    valid_ids = get_valid_crop_ids(db=target_db)
    errors = validate_crop_submission(payload, valid_crop_ids=valid_ids)
    if errors:
        return {
            "submitted": False,
            "validationErrors": errors,
            "submission": sub_info,
            "session": _serialize_session(doc, db=target_db),
        }

    lang = clean_text(language).lower() if language else (doc.get("language") or "en")
    comparison = compare_markets_and_summarize(payload, wait_days=0, save_history=False, db=target_db)
    submission_id = save_crop_submission(payload, language=lang, preferred_sort=sort_by, db=target_db)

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
        db=target_db,
    )

    now = datetime.now(timezone.utc)
    update_doc = {
        "collectedFields": fields,
        "fieldSources": field_sources,
        "skippedOptionalFields": skipped_optional,
        "status": "submitted",
        "submissionId": submission_id,
        "comparisonId": saved["comparisonId"],
        "updatedAt": now,
    }
    try:
        target_db[SESSION_COLLECTION].update_one({"sessionId": sid}, {"$set": update_doc})
    except PyMongoError as exc:
        logger.error("MongoDB error marking session submitted: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc

    doc.update(update_doc)
    return {
        "submitted": True,
        "sessionId": sid,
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
        "session": _serialize_session(doc, db=target_db),
    }
