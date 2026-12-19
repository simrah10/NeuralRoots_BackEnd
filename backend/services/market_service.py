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
from services.mandi_directory import DEMO_PRICE_DISCLAIMER
from services.mandi_service import (
    DEFAULT_DATA_SOURCE,
    DEFAULT_DATA_SOURCE_LABEL,
    PRICE_UNIT,
    build_crop_profile_from_mandi,
    build_freshness_info,
    build_mapped_demo_markets,
    compare_mandi_markets,
    find_matching_mandi_markets,
    get_mandi_crop_ids,
)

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


def get_valid_crop_ids(db=None) -> set[str]:
    """Return all valid crop IDs from reference crops plus imported mandi commodities."""
    ref_ids = {c["id"] for c in get_all_crops(db=db)}
    try:
        mandi_ids = get_mandi_crop_ids(db=db)
    except DatabaseConnectionError:
        mandi_ids = set()
    return ref_ids | mandi_ids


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
    use_mandi_data: bool = True,
    include_all_locations: bool = False,
    include_demo_fallback: bool = True,
    demo_source: str = "mapped_mandis",
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    arrival_date: Optional[str] = None,
    cost_params: Optional[dict[str, Any]] = None,
    db=None,
) -> dict[str, Any]:
    """Run market comparison grounded in actual AGMARKNET mandi data with honest demo fallback."""
    crop_id = str(crop_input["cropId"]).strip()
    crop = get_crop_by_id(crop_id, db=db)

    match: Optional[dict[str, Any]] = None
    if use_mandi_data:
        match = find_matching_mandi_markets(
            crop_id=crop_id,
            location=str(crop_input.get("location") or ""),
            quality_grade=str(crop_input.get("qualityGrade") or "B"),
            state=state or crop_input.get("state"),
            district=district or crop_input.get("district"),
            market=market or crop_input.get("market"),
            variety=variety or crop_input.get("variety"),
            grade=grade or crop_input.get("grade"),
            arrival_date=arrival_date or crop_input.get("arrivalDate"),
            include_all_locations=include_all_locations,
            cost_params=cost_params,
            db=db,
        )

    actual_markets_list: list[dict[str, Any]] = []
    demo_markets_list: list[dict[str, Any]] = []

    if match and match["matched"]:
        records_used = match["recordsUsed"]
        if crop is None:
            crop = build_crop_profile_from_mandi(crop_id, records_used)
        else:
            distinct_dates = sorted({r["arrivalDate"] for r in records_used if r.get("arrivalDate")})
            modal_prices = [
                float(r["modalPrice"]) for r in records_used if isinstance(r.get("modalPrice"), (int, float)) and r["modalPrice"] > 0
            ]
            crop = {
                **crop,
                "referencePricePerQuintal": round(sum(modal_prices) / len(modal_prices)) if modal_prices else crop["referencePricePerQuintal"],
                "trendBasis": "insufficient_history" if len(distinct_dates) < 2 else "historical_records",
            }

        all_ranked = compare_mandi_markets(
            match["markets"],
            crop,
            crop_input,
            wait_days=wait_days,
            sort_by="netProceeds",
            market_type="All",
            cost_params=cost_params,
        )
        filtered_sorted = compare_mandi_markets(
            match["markets"],
            crop,
            crop_input,
            wait_days=wait_days,
            sort_by=sort_by,
            market_type=market_type,
            cost_params=cost_params,
        )
        actual_markets_list = filtered_sorted

        meta = match["metadata"]
        latest_matched_date = max((m["priceDate"] for m in all_ranked if m.get("priceDate")), default=meta.get("latestArrivalDate"))
        freshness = build_freshness_info(latest_matched_date)
        has_any_distance = any(isinstance(m.get("distanceKm"), (int, float)) and m["distanceKm"] > 0 for m in all_ranked)
        data_source_info = {
            "mode": "agmarknet_mandi",
            "isActualPrice": True,
            "isDemoFallback": False,
            "dataSource": meta.get("dataSource") or DEFAULT_DATA_SOURCE,
            "dataSourceLabel": meta.get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
            "priceUnit": PRICE_UNIT,
            "locationMatchLevel": match["locationMatchLevel"],
            "priceDate": latest_matched_date,
            "priceDateDisplay": freshness["priceDateDisplay"],
            "lastUpdatedDate": meta.get("lastUpdatedDate"),
            "lastImportedAt": meta.get("lastImportedAt"),
            "isToday": freshness["isToday"],
            "isHistorical": freshness["isHistorical"],
            "ageDays": freshness["ageDays"],
            "priceFreshnessLabel": freshness["priceFreshnessLabel"],
            "costSource": "farmer_adjusted_estimates" if cost_params else ("estimated_defaults" if has_any_distance else "estimated_defaults_no_distance"),
            "costNote": (
                "Mandi prices are actual AGMARKNET CSV figures. Loading, unloading, mandi fees, storage, "
                "and spoilage are estimated unless overridden; transport is excluded when distance is unknown."
            ),
            "matchedRecords": len(records_used),
            "matchedMarkets": len(all_ranked),
            "actualCount": len(all_ranked),
            "demoCount": 0,
            "availableLocationsForCrop": match["availableLocationsForCrop"],
            "warnings": match["warnings"],
            "message": (
                f"Using actual AGMARKNET mandi prices ({freshness['priceDateDisplay']}) matched at "
                f"{match['locationMatchLevel']} level."
            ),
        }
    else:
        meta = match["metadata"] if match else None
        available_locs = match["availableLocationsForCrop"] if match else []
        match_warnings = match["warnings"] if match else []

        if not crop:
            if not match or not match["availableLocationsForCrop"]:
                raise ValueError(f"Unknown crop '{crop_id}'")
            crop = build_crop_profile_from_mandi(crop_id, [{"commodityNormalized": crop_id.replace("-", " ").title()}])
            return {
                "comparisonId": None,
                "crop": crop,
                "markets": [],
                "actualMarkets": [],
                "demoMarkets": [],
                "bestMarket": None,
                "runnerUpMarket": None,
                "summary": {
                    "totalMarkets": 0,
                    "actualCount": 0,
                    "demoCount": 0,
                    "bestNetProceeds": 0,
                    "lowestNetProceeds": 0,
                    "averageNetProceeds": 0,
                    "netSpread": 0,
                    "highestHeadlinePriceMarket": None,
                    "nearestMarket": None,
                },
                "dataSourceInfo": {
                    "mode": "no_data",
                    "isActualPrice": False,
                    "isDemoFallback": False,
                    "dataSource": (meta or {}).get("dataSource") or DEFAULT_DATA_SOURCE,
                    "dataSourceLabel": (meta or {}).get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
                    "priceUnit": PRICE_UNIT,
                    "locationMatchLevel": "none",
                    "priceDate": None,
                    "priceDateDisplay": None,
                    "lastUpdatedDate": (meta or {}).get("lastUpdatedDate"),
                    "lastImportedAt": (meta or {}).get("lastImportedAt"),
                    "isToday": False,
                    "isHistorical": False,
                    "ageDays": None,
                    "priceFreshnessLabel": "No matching mandi price records available",
                    "costSource": "none",
                    "matchedRecords": 0,
                    "matchedMarkets": 0,
                    "actualCount": 0,
                    "demoCount": 0,
                    "availableLocationsForCrop": available_locs,
                    "warnings": match_warnings,
                    "message": (
                        f"No actual AGMARKNET mandi price records matched '{crop['name']}' in "
                        f"'{crop_input.get('location', '')}'. Demo prices are not available for this crop."
                    ),
                },
            }

        if not include_demo_fallback:
            return {
                "comparisonId": None,
                "crop": crop,
                "markets": [],
                "actualMarkets": [],
                "demoMarkets": [],
                "bestMarket": None,
                "runnerUpMarket": None,
                "summary": {
                    "totalMarkets": 0,
                    "actualCount": 0,
                    "demoCount": 0,
                    "bestNetProceeds": 0,
                    "lowestNetProceeds": 0,
                    "averageNetProceeds": 0,
                    "netSpread": 0,
                    "highestHeadlinePriceMarket": None,
                    "nearestMarket": None,
                },
                "dataSourceInfo": {
                    "mode": "no_data",
                    "isActualPrice": False,
                    "isDemoFallback": False,
                    "dataSource": (meta or {}).get("dataSource") or DEFAULT_DATA_SOURCE,
                    "dataSourceLabel": (meta or {}).get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
                    "priceUnit": PRICE_UNIT,
                    "locationMatchLevel": "none",
                    "priceDate": None,
                    "priceDateDisplay": None,
                    "lastUpdatedDate": (meta or {}).get("lastUpdatedDate"),
                    "lastImportedAt": (meta or {}).get("lastImportedAt"),
                    "isToday": False,
                    "isHistorical": False,
                    "ageDays": None,
                    "priceFreshnessLabel": "No matching mandi price records available",
                    "costSource": "none",
                    "matchedRecords": 0,
                    "matchedMarkets": 0,
                    "actualCount": 0,
                    "demoCount": 0,
                    "availableLocationsForCrop": available_locs,
                    "warnings": match_warnings,
                    "message": (
                        f"No actual AGMARKNET mandi price records matched '{crop['name']}' in "
                        f"'{crop_input.get('location', '')}'."
                    ),
                },
            }

        if demo_source == "legacy_seed":
            all_markets = get_all_markets(None, db=db)
            all_ranked_raw = compare_all_markets(
                all_markets, crop, crop_input, wait_days=wait_days, sort_by="netProceeds", market_type="All"
            )
            filtered_raw = compare_all_markets(
                all_markets, crop, crop_input, wait_days=wait_days, sort_by=sort_by, market_type=market_type
            )
            sample_flags = {
                "priceSource": "sample",
                "priceType": "demo",
                "isActualPrice": False,
                "isDemoPrice": True,
                "isDemoFallback": True,
                "priceDate": None,
                "priceDateDisplay": None,
                "priceUnit": PRICE_UNIT,
                "priceBasis": "sample_reference",
                "isToday": False,
                "isHistorical": False,
                "priceFreshnessLabel": "Sample Demo Price (not live mandi data)",
                "costSource": "sample_estimates",
            }
            all_ranked = [{**m, **sample_flags} for m in all_ranked_raw]
            filtered_sorted = [{**m, **sample_flags} for m in filtered_raw]
            data_source_label = "NeuralRoots Legacy Sample Demo Data"
            freshness_label = "Sample Demo Fallback (not actual AGMARKNET mandi prices)"
            cost_source_val = "sample_estimates"
        else:
            # Default: deterministic demo prices across the 23 verified coordinate-backed mandis (zero fictional markets)
            all_ranked = build_mapped_demo_markets(
                crop, crop_input, excluded_match_keys=set(), wait_days=wait_days, cost_params=cost_params
            )
            filtered_sorted = list(all_ranked)
            if market_type and market_type != "All":
                filtered_sorted = [m for m in filtered_sorted if m.get("type") == market_type]
            if sort_by == "distanceKm":
                filtered_sorted = sorted(
                    filtered_sorted,
                    key=lambda x: (
                        0 if isinstance(x.get("distanceKm"), (int, float)) and x["distanceKm"] > 0 else 1,
                        float(x["distanceKm"]) if isinstance(x.get("distanceKm"), (int, float)) and x["distanceKm"] > 0 else float("inf"),
                    ),
                )
            elif sort_by == "pricePerQuintal":
                filtered_sorted = sorted(filtered_sorted, key=lambda x: x["pricePerQuintal"], reverse=True)
            data_source_label = "Deterministic Demo Fallback (23 Mapped Mandis)"
            freshness_label = DEMO_PRICE_DISCLAIMER
            cost_source_val = "demo_estimates_no_distance"

        demo_markets_list = filtered_sorted
        data_source_info = {
            "mode": "demo_fallback",
            "demoSource": demo_source,
            "isActualPrice": False,
            "isDemoFallback": True,
            "dataSource": "demo_deterministic" if demo_source != "legacy_seed" else "sample",
            "dataSourceLabel": data_source_label,
            "priceUnit": PRICE_UNIT,
            "locationMatchLevel": "none",
            "priceDate": None,
            "priceDateDisplay": None,
            "lastUpdatedDate": (meta or {}).get("lastUpdatedDate"),
            "lastImportedAt": (meta or {}).get("lastImportedAt"),
            "isToday": False,
            "isHistorical": False,
            "ageDays": None,
            "priceFreshnessLabel": freshness_label,
            "costSource": cost_source_val,
            "matchedRecords": 0,
            "matchedMarkets": 0,
            "actualCount": 0,
            "demoCount": len(all_ranked),
            "availableLocationsForCrop": available_locs,
            "warnings": match_warnings,
            "message": (
                "No actual AGMARKNET mandi price records matched your crop and location. "
                "Showing clearly labelled deterministic demo estimates for verified mapped mandis."
            ),
        }

    best_market = all_ranked[0] if all_ranked else None
    runner_up = all_ranked[1] if len(all_ranked) > 1 else None

    df = pd.DataFrame(all_ranked)
    valid_distance_rows = [
        m for m in all_ranked
        if isinstance(m.get("distanceKm"), (int, float)) and m["distanceKm"] > 0
    ]
    nearest_market_name = (
        min(valid_distance_rows, key=lambda m: float(m["distanceKm"]))["name"]
        if valid_distance_rows
        else None
    )

    summary = {
        "totalMarkets": len(all_ranked),
        "actualCount": len([m for m in all_ranked if m.get("isActualPrice") is True]),
        "demoCount": len([m for m in all_ranked if m.get("isDemoFallback") is True]),
        "bestNetProceeds": float(df["netProceeds"].max()) if not df.empty else 0,
        "lowestNetProceeds": float(df["netProceeds"].min()) if not df.empty else 0,
        "averageNetProceeds": round(float(df["netProceeds"].mean()), 2) if not df.empty else 0,
        "netSpread": float(df["netProceeds"].max() - df["netProceeds"].min()) if not df.empty else 0,
        "highestHeadlinePriceMarket": str(df.loc[df["pricePerQuintal"].idxmax(), "name"]) if not df.empty else None,
        "nearestMarket": nearest_market_name,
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
            data_source_info=data_source_info,
            db=db,
        )

    return {
        "comparisonId": comparison_id,
        "crop": crop,
        "markets": filtered_sorted,
        "actualMarkets": actual_markets_list,
        "demoMarkets": demo_markets_list,
        "bestMarket": best_market,
        "runnerUpMarket": runner_up,
        "summary": summary,
        "dataSourceInfo": data_source_info,
    }


def save_comparison_history(
    submission_id: Optional[str],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days_preview: int,
    best_market: dict[str, Any],
    recommendation_label: str,
    results: list[dict[str, Any]],
    data_source_info: Optional[dict[str, Any]] = None,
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
        "dataSourceInfo": data_source_info,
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
    if doc.get("dataSourceInfo") is not None:
        item["dataSourceInfo"] = doc["dataSourceInfo"]
    return item
