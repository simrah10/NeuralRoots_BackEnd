"""Market, crop, and comparison history MongoDB data access & analytics service."""

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

import pandas as pd
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError

from database.db import (
    DatabaseConnectionError,
    get_db,
    parse_object_id,
    serialize_doc,
)
from services.calculation_service import compare_all_markets

logger = logging.getLogger(__name__)


def _clean_doc(doc: dict[str, Any]) -> dict[str, Any]:
    serialized = serialize_doc(doc) or {}
    serialized.pop("_id", None)
    serialized.pop("recordType", None)
    return serialized


def get_all_crops(db=None) -> list[dict[str, Any]]:
    try:
        target_db = db if db is not None else get_db()
        cursor = target_db["crops"].find({"recordType": "reference"}).sort([("isCustom", ASCENDING), ("_id", ASCENDING)])
        return [_clean_doc(doc) for doc in cursor]
    except PyMongoError as exc:
        logger.error("MongoDB error in get_all_crops: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_crop_by_id(crop_id: str, db=None) -> Optional[dict[str, Any]]:
    try:
        target_db = db if db is not None else get_db()
        doc = target_db["crops"].find_one({"id": crop_id, "recordType": "reference"})
        return _clean_doc(doc) if doc else None
    except PyMongoError as exc:
        logger.error("MongoDB error in get_crop_by_id: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def create_crop(payload: dict[str, Any], db=None) -> dict[str, Any]:
    """Create a custom crop reference document in MongoDB."""
    name = str(payload["name"]).strip()
    crop_id = str(payload.get("id") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))
    category = str(payload["category"]).strip()
    default_unit = payload.get("defaultUnit") or "quintals"
    ref_price = float(payload["referencePricePerQuintal"])
    min_price = float(payload.get("typicalMinPrice", round(ref_price * 0.88)))
    max_price = float(payload.get("typicalMaxPrice", round(ref_price * 1.15)))

    shelf_life = payload.get("shelfLifeDays") or {}
    spoilage = payload.get("dailySpoilageRate") or {}
    storage_cost = payload.get("storageCostPerQuintalPerDay") or {}
    price_history = payload.get("priceHistory") or [
        {"day": "Day -7", "price": round(ref_price * 0.97), "type": "sample"},
        {"day": "Today", "price": round(ref_price), "type": "sample"},
        {"day": "+7 Days", "price": round(ref_price * 1.02), "type": "estimate"},
    ]

    doc = {
        "id": crop_id,
        "recordType": "reference",
        "name": name,
        "category": category,
        "defaultUnit": default_unit,
        "referencePricePerQuintal": ref_price,
        "typicalRange": [min_price, max_price],
        "shelfLifeDays": {
            "proper": int(shelf_life.get("proper", 45)),
            "basic": int(shelf_life.get("basic", 20)),
            "none": int(shelf_life.get("none", 7)),
        },
        "dailySpoilageRate": {
            "proper": float(spoilage.get("proper", 0.001)),
            "basic": float(spoilage.get("basic", 0.003)),
            "none": float(spoilage.get("none", 0.01)),
        },
        "storageCostPerQuintalPerDay": {
            "proper": float(storage_cost.get("proper", 2.5)),
            "basic": float(storage_cost.get("basic", 1.0)),
            "none": float(storage_cost.get("none", 0.0)),
        },
        "trendDirection": str(payload.get("trendDirection", "steady")),
        "trend7DayPct": float(payload.get("trend7DayPct", 1.0)),
        "waitGainPerDayPct": float(payload.get("waitGainPerDayPct", 0.15)),
        "peakWaitDay": int(payload.get("peakWaitDay", 7)),
        "priceHistory": price_history,
        "tip": str(payload.get("tip") or f"Store {name.lower()} in a clean, dry place and compare net proceeds across markets."),
        "isCustom": True,
        "createdAt": datetime.now(timezone.utc),
    }

    try:
        target_db = db if db is not None else get_db()
        target_db["crops"].insert_one(doc)
        return _clean_doc(doc)
    except DuplicateKeyError:
        raise ValueError("A crop with that name or ID already exists.")
    except PyMongoError as exc:
        logger.error("MongoDB error in create_crop: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_all_markets(market_type: Optional[str] = None, db=None) -> list[dict[str, Any]]:
    try:
        target_db = db if db is not None else get_db()
        query: dict[str, Any] = {}
        if market_type and market_type != "All":
            query["type"] = market_type
        cursor = target_db["markets"].find(query).sort("_id", ASCENDING)
        return [_clean_doc(doc) for doc in cursor]
    except PyMongoError as exc:
        logger.error("MongoDB error in get_all_markets: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def save_crop_submission(
    crop_input: dict[str, Any],
    language: str = "en",
    preferred_sort: str = "netProceeds",
    db=None,
) -> str:
    """Persist minimal farmer info in 'farmers' and crop submission in 'crops', returning submission ObjectId string."""
    location = str(crop_input["location"]).strip()
    farmer_name = str(crop_input.get("farmerName") or "").strip() or None
    now = datetime.now(timezone.utc)

    try:
        target_db = db if db is not None else get_db()

        farmer_doc: dict[str, Any] = {
            "location": location,
            "preferredLanguage": language,
            "createdAt": now,
        }
        if farmer_name:
            farmer_doc["name"] = farmer_name

        farmer_res = target_db["farmers"].insert_one(farmer_doc)

        submission_doc = {
            "recordType": "submission",
            "farmerRef": farmer_res.inserted_id,
            "cropId": crop_input["cropId"],
            "location": location,
            "quantity": float(crop_input["quantity"]),
            "unit": crop_input["unit"],
            "qualityGrade": crop_input["qualityGrade"],
            "harvestDate": crop_input["harvestDate"],
            "maxWaitDays": int(float(crop_input["maxWaitDays"])),
            "storageAvailability": crop_input["storageAvailability"],
            "preferredSort": preferred_sort,
            "createdAt": now,
        }
        sub_res = target_db["crops"].insert_one(submission_doc)
        return str(sub_res.inserted_id)
    except PyMongoError as exc:
        logger.error("MongoDB error in save_crop_submission: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def compare_markets_and_summarize(
    crop_input: dict[str, Any],
    wait_days: float = 0,
    sort_by: str = "netProceeds",
    market_type: str = "All",
    save_history: bool = False,
    submission_id: Optional[str] = None,
    recommendation_label: str = "Sell Now",
    db=None,
) -> dict[str, Any]:
    """Run market comparison and compute Pandas summary metrics."""
    crop = get_crop_by_id(crop_input["cropId"], db=db)
    if not crop:
        raise ValueError(f"Unknown crop '{crop_input['cropId']}'")

    all_markets = get_all_markets(None, db=db)
    all_ranked = compare_all_markets(
        all_markets, crop, crop_input, wait_days=wait_days, sort_by="netProceeds", market_type="All"
    )
    best_market = all_ranked[0] if all_ranked else None
    runner_up = all_ranked[1] if len(all_ranked) > 1 else None

    filtered_sorted = compare_all_markets(
        all_markets, crop, crop_input, wait_days=wait_days, sort_by=sort_by, market_type=market_type
    )

    df = pd.DataFrame(all_ranked)
    summary = {
        "totalMarkets": len(all_ranked),
        "bestNetProceeds": float(df["netProceeds"].max()) if not df.empty else 0,
        "lowestNetProceeds": float(df["netProceeds"].min()) if not df.empty else 0,
        "averageNetProceeds": round(float(df["netProceeds"].mean()), 2) if not df.empty else 0,
        "netSpread": float(df["netProceeds"].max() - df["netProceeds"].min()) if not df.empty else 0,
        "highestHeadlinePriceMarket": str(df.loc[df["pricePerQuintal"].idxmax(), "name"]) if not df.empty else None,
        "nearestMarket": str(df.loc[df["distanceKm"].idxmin(), "name"]) if not df.empty else None,
    }

    comparison_id = None
    if save_history and best_market:
        comparison_id = save_comparison_history(
            submission_id=submission_id,
            crop=crop,
            crop_input=crop_input,
            wait_days_preview=int(wait_days),
            best_market=best_market,
            recommendation_label=recommendation_label,
            results=all_ranked,
            db=db,
        )

    return {
        "comparisonId": comparison_id,
        "crop": crop,
        "markets": filtered_sorted,
        "bestMarket": best_market,
        "runnerUpMarket": runner_up,
        "summary": summary,
    }


def save_comparison_history(
    submission_id: Optional[str],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days_preview: int,
    best_market: dict[str, Any],
    recommendation_label: str,
    results: list[dict[str, Any]],
    db=None,
) -> str:
    now = datetime.now(timezone.utc)
    sub_oid = parse_object_id(submission_id) if submission_id else None

    doc = {
        "submissionRef": sub_oid,
        "cropId": crop["id"],
        "cropName": crop["name"],
        "location": str(crop_input["location"]).strip(),
        "quantity": float(crop_input["quantity"]),
        "unit": crop_input["unit"],
        "qualityGrade": crop_input["qualityGrade"],
        "harvestDate": crop_input["harvestDate"],
        "maxWaitDays": int(float(crop_input["maxWaitDays"])),
        "storageAvailability": crop_input["storageAvailability"],
        "waitDaysPreview": wait_days_preview,
        "bestMarketId": best_market["id"],
        "bestMarketName": best_market["name"],
        "estimatedNetProceeds": best_market["netProceeds"],
        "recommendation": recommendation_label,
        "marketsCompared": [m["id"] for m in results],
        "results": results,
        "createdAt": now,
    }

    try:
        target_db = db if db is not None else get_db()
        res = target_db["comparison_history"].insert_one(doc)
        return str(res.inserted_id)
    except PyMongoError as exc:
        logger.error("MongoDB error in save_comparison_history: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_comparison_history(limit: int = 20, db=None) -> list[dict[str, Any]]:
    try:
        target_db = db if db is not None else get_db()
        cursor = (
            target_db["comparison_history"]
            .find({}, {"results": 0})
            .sort("createdAt", DESCENDING)
            .limit(limit)
        )
        return [_format_history_doc(doc, include_results=False) for doc in cursor]
    except PyMongoError as exc:
        logger.error("MongoDB error in get_comparison_history: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_comparison_history_by_id(history_id: str, db=None) -> Optional[dict[str, Any]]:
    oid = parse_object_id(history_id)
    if oid is None:
        raise ValueError("Invalid comparison history ID format.")
    try:
        target_db = db if db is not None else get_db()
        doc = target_db["comparison_history"].find_one({"_id": oid})
        return _format_history_doc(doc, include_results=True) if doc else None
    except PyMongoError as exc:
        logger.error("MongoDB error in get_comparison_history_by_id: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def _format_history_doc(doc: dict[str, Any], include_results: bool = False) -> dict[str, Any]:
    created_at = doc.get("createdAt")
    created_str = created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or "")
    item = {
        "id": str(doc["_id"]),
        "dateLabel": created_str[:10] if created_str else "Recent",
        "cropId": doc["cropId"],
        "cropName": doc["cropName"],
        "location": doc["location"],
        "quantity": doc["quantity"],
        "unit": doc["unit"],
        "qualityGrade": doc["qualityGrade"],
        "harvestDate": doc["harvestDate"],
        "maxWaitDays": doc["maxWaitDays"],
        "storageAvailability": doc["storageAvailability"],
        "waitDaysPreview": doc.get("waitDaysPreview", 0),
        "bestMarketId": doc["bestMarketId"],
        "bestMarketName": doc["bestMarketName"],
        "estimatedNetProceeds": doc["estimatedNetProceeds"],
        "recommendation": doc.get("recommendation", "Sell Now"),
        "createdAt": created_str,
    }
    if include_results:
        item["results"] = doc.get("results", [])
    return item
