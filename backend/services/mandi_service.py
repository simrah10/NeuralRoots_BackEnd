"""MongoDB query, freshness, location matching, and cost-breakdown service for AGMARKNET mandi prices."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from database.db import DatabaseConnectionError, get_db
from services.calculation_service import to_quintals
from services.mandi_directory import (
    DEMO_PRICE_DISCLAIMER,
    PUBLISHED_MANDI_COORDINATES,
    attach_published_coordinates,
    compute_demo_cost_meta,
    compute_deterministic_demo_price,
    get_base_directory_entries,
    make_mandi_id,
    make_mandi_match_key,
    normalize_mandi_key,
)
from services.market_price_service import (
    DEMO_TOOLTIP_TEXT,
    generate_deterministic_demo_price,
    resolve_market_price,
)
from services.mandi_import_service import (
    COLLECTION_NAME,
    DEFAULT_DATA_SOURCE,
    DEFAULT_DATA_SOURCE_LABEL,
    PRICE_UNIT,
    clean_text,
    normalize_commodity,
    normalize_key,
    parse_arrival_date,
)
from utils.formatters import js_round, js_to_fixed

logger = logging.getLogger(__name__)

# IST fixed offset (UTC+05:30) avoids tzdata dependency on Windows/minimal containers
IST = timezone(timedelta(hours=5, minutes=30))

# Transparent default cost assumptions used ONLY for logistics/fee estimates when actual costs are absent from CSV
DEFAULT_MANDI_COST_PARAMS: dict[str, float] = {
    "sameMarketDistanceKm": 12.0,
    "sameDistrictDistanceKm": 20.0,
    "sameStateDistanceKm": 50.0,
    "otherStateDistanceKm": 140.0,
    "transportBaseFee": 350.0,
    "transportPerKmPerQuintal": 1.9,
    "loadingPerQuintal": 20.0,
    "unloadingPerQuintal": 18.0,
    "marketFeeRate": 0.02,
    "otherCosts": 0.0,
}

# Category inference for mandi commodities outside SEED_CROPS (used for spoilage/shelf-life defaults)
_CATEGORY_DEFAULTS: dict[str, dict[str, Any]] = {
    "Vegetable": {
        "shelfLifeDays": {"proper": 14, "basic": 6, "none": 2},
        "dailySpoilageRate": {"proper": 0.014, "basic": 0.035, "none": 0.08},
        "storageCostPerQuintalPerDay": {"proper": 8.0, "basic": 2.5, "none": 0.0},
    },
    "Fruit": {
        "shelfLifeDays": {"proper": 20, "basic": 7, "none": 3},
        "dailySpoilageRate": {"proper": 0.012, "basic": 0.03, "none": 0.075},
        "storageCostPerQuintalPerDay": {"proper": 9.0, "basic": 3.0, "none": 0.0},
    },
    "Pulse": {
        "shelfLifeDays": {"proper": 120, "basic": 55, "none": 18},
        "dailySpoilageRate": {"proper": 0.0005, "basic": 0.0016, "none": 0.005},
        "storageCostPerQuintalPerDay": {"proper": 2.0, "basic": 0.9, "none": 0.0},
    },
    "Oilseed": {
        "shelfLifeDays": {"proper": 100, "basic": 45, "none": 15},
        "dailySpoilageRate": {"proper": 0.0006, "basic": 0.002, "none": 0.006},
        "storageCostPerQuintalPerDay": {"proper": 2.2, "basic": 1.0, "none": 0.0},
    },
    "Commercial Crop": {
        "shelfLifeDays": {"proper": 120, "basic": 60, "none": 20},
        "dailySpoilageRate": {"proper": 0.0004, "basic": 0.0015, "none": 0.004},
        "storageCostPerQuintalPerDay": {"proper": 2.5, "basic": 1.0, "none": 0.0},
    },
    "Grain": {
        "shelfLifeDays": {"proper": 90, "basic": 40, "none": 14},
        "dailySpoilageRate": {"proper": 0.0006, "basic": 0.002, "none": 0.0055},
        "storageCostPerQuintalPerDay": {"proper": 1.8, "basic": 0.8, "none": 0.0},
    },
}

_COMMODITY_CATEGORY_MAP: dict[str, str] = {
    "tomato": "Vegetable",
    "onion": "Vegetable",
    "potato": "Vegetable",
    "carrot": "Vegetable",
    "cauliflower": "Vegetable",
    "radish": "Vegetable",
    "turnip": "Vegetable",
    "field-pea": "Vegetable",
    "apple": "Fruit",
    "banana": "Fruit",
    "bengal-gram": "Pulse",
    "groundnut": "Oilseed",
    "groundnut-seed": "Oilseed",
    "soybean": "Oilseed",
    "cotton": "Commercial Crop",
    "bajra": "Grain",
    "rice": "Grain",
    "wheat": "Grain",
}

_SAFE_SORT_FIELDS: dict[str, str] = {
    "arrivalDate": "arrivalDate",
    "modalPrice": "modalPrice",
    "minPrice": "minPrice",
    "maxPrice": "maxPrice",
    "market": "market",
    "commodity": "commodityNormalized",
    "state": "state",
    "district": "district",
}

# Match common user/UI crop queries to canonical crop IDs
_CROP_QUERY_ALIASES: dict[str, str] = {
    "paddy": "rice",
    "dhan": "rice",
    "rice (paddy)": "rice",
    "rice": "rice",
    "raddish": "radish",
    "radish": "radish",
    "bengal gram": "bengal-gram",
    "gram": "bengal-gram",
    "chana": "bengal-gram",
    "bajra": "bajra",
    "pearl millet": "bajra",
    "cumbu": "bajra",
    "soyabean": "soybean",
    "ground nut": "groundnut",
    "groundnut": "groundnut",
    "ground nut seed": "groundnut-seed",
    "groundnut seed": "groundnut-seed",
}


def _ist_today_date() -> datetime.date:
    return datetime.now(IST).date()


def format_date_display(iso_date: Optional[str]) -> Optional[str]:
    if not iso_date:
        return None
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d")
        return dt.strftime("%d/%m/%Y")
    except ValueError:
        return iso_date


def build_freshness_info(arrival_date_iso: Optional[str]) -> dict[str, Any]:
    """Classify price date honestly as today's reported data vs historical (never fake live)."""
    if not arrival_date_iso:
        return {
            "priceDate": None,
            "priceDateDisplay": None,
            "isToday": False,
            "isHistorical": False,
            "ageDays": None,
            "priceFreshnessLabel": "No price date available",
        }
    try:
        rec_date = datetime.strptime(arrival_date_iso, "%Y-%m-%d").date()
    except ValueError:
        return {
            "priceDate": arrival_date_iso,
            "priceDateDisplay": arrival_date_iso,
            "isToday": False,
            "isHistorical": True,
            "ageDays": None,
            "priceFreshnessLabel": f"Reported date: {arrival_date_iso}",
        }

    today = _ist_today_date()
    age_days = (today - rec_date).days
    display = rec_date.strftime("%d/%m/%Y")

    if age_days == 0:
        label = f"Reported today ({display}) from AGMARKNET CSV"
        is_historical = False
        is_today = True
    elif age_days == 1:
        label = f"Historical price from yesterday ({display}) — not today's live rate"
        is_historical = True
        is_today = False
    elif age_days > 1:
        label = f"Historical price from {display} ({age_days} days old) — not today's live rate"
        is_historical = True
        is_today = False
    else:
        label = f"Dated {display} (ahead of current server date)"
        is_historical = True
        is_today = False

    return {
        "priceDate": arrival_date_iso,
        "priceDateDisplay": display,
        "isToday": is_today,
        "isHistorical": is_historical,
        "ageDays": age_days,
        "priceFreshnessLabel": label,
    }


def _serialize_mandi_doc(doc: dict[str, Any]) -> dict[str, Any]:
    freshness = build_freshness_info(doc.get("arrivalDate"))
    imported_at = doc.get("importedAt")
    updated_at = doc.get("updatedAt")
    return attach_published_coordinates({
        "id": str(doc.get("_id", doc.get("recordKey", ""))),
        "marketId": make_mandi_id(doc.get("state") or "", doc.get("district") or "", doc.get("market") or ""),
        "state": doc.get("state"),
        "district": doc.get("district"),
        "market": doc.get("market"),
        "commodity": doc.get("commodity"),
        "commodityNormalized": doc.get("commodityNormalized") or doc.get("commodity"),
        "cropId": doc.get("cropId"),
        "variety": doc.get("variety"),
        "grade": doc.get("grade"),
        "arrivalDate": doc.get("arrivalDate"),
        "arrivalDateDisplay": freshness["priceDateDisplay"],
        "minPrice": doc.get("minPrice"),
        "maxPrice": doc.get("maxPrice"),
        "modalPrice": doc.get("modalPrice"),
        "priceUnit": doc.get("priceUnit") or PRICE_UNIT,
        "quantity": doc.get("quantity"),
        "quantityUnit": doc.get("quantityUnit"),
        "dataSource": doc.get("dataSource") or DEFAULT_DATA_SOURCE,
        "dataSourceLabel": doc.get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
        "sourceFile": doc.get("sourceFile"),
        "isActualPrice": True,
        "isDemoPrice": False,
        "isDemoFallback": False,
        "isDirectoryOnly": False,
        "priceType": "actual",
        "isToday": freshness["isToday"],
        "isHistorical": freshness["isHistorical"],
        "ageDays": freshness["ageDays"],
        "priceFreshnessLabel": freshness["priceFreshnessLabel"],
        "dataWarnings": doc.get("dataWarnings") or [],
        "importedAt": imported_at.isoformat() if isinstance(imported_at, datetime) else None,
        "updatedAt": updated_at.isoformat() if isinstance(updated_at, datetime) else None,
    })


def _build_crop_query(raw_crop: str) -> dict[str, Any]:
    cleaned = clean_text(raw_crop)
    lower = cleaned.lower()
    if not lower:
        return {}

    if lower in _CROP_QUERY_ALIASES:
        canonical_id = _CROP_QUERY_ALIASES[lower]
        return {
            "$or": [
                {"cropId": canonical_id},
                {"commodityKey": lower},
                {"commodityNormalizedKey": lower},
            ]
        }

    norm_display, norm_id = normalize_commodity(cleaned)
    escaped = re.escape(lower)
    return {
        "$or": [
            {"cropId": lower},
            {"cropId": norm_id},
            {"commodityKey": lower},
            {"commodityNormalizedKey": lower},
            {"commodityNormalizedKey": normalize_key(norm_display)},
            {"commodityKey": {"$regex": f"^{escaped}(?:\\s|\\(|$)", "$options": "i"}},
            {"commodityNormalizedKey": {"$regex": f"^{escaped}(?:\\s|\\(|$)", "$options": "i"}},
        ]
    }


def _build_text_filter(field_key: str, raw_value: Optional[str], exact: bool = False) -> Optional[dict[str, Any]]:
    val = normalize_key(raw_value)
    if not val:
        return None
    if exact:
        return {field_key: val}
    escaped = re.escape(val)
    return {field_key: {"$regex": escaped, "$options": "i"}}


def get_mandi_dataset_metadata(db=None) -> dict[str, Any]:
    """Return recency and provenance metadata for the mandi_prices collection."""
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        total = col.count_documents({})
        if total == 0:
            return {
                "hasData": False,
                "totalRecords": 0,
                "earliestArrivalDate": None,
                "latestArrivalDate": None,
                "lastUpdatedDate": None,
                "lastImportedAt": None,
                "dataSource": DEFAULT_DATA_SOURCE,
                "dataSourceLabel": DEFAULT_DATA_SOURCE_LABEL,
                "priceUnit": PRICE_UNIT,
                "isHistorical": False,
                "isToday": False,
                "priceFreshnessLabel": "No mandi price data imported yet",
            }

        latest_doc = col.find_one(sort=[("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)])
        earliest_doc = col.find_one(sort=[("arrivalDate", ASCENDING)])
        latest_updated_doc = col.find_one(sort=[("updatedAt", DESCENDING), ("importedAt", DESCENDING)])

        latest_date = latest_doc.get("arrivalDate") if latest_doc else None
        earliest_date = earliest_doc.get("arrivalDate") if earliest_doc else None
        last_imp = (
            latest_updated_doc.get("updatedAt") or latest_updated_doc.get("importedAt")
            if latest_updated_doc
            else None
        )
        freshness = build_freshness_info(latest_date)
        return {
            "hasData": True,
            "totalRecords": int(total),
            "earliestArrivalDate": earliest_date,
            "latestArrivalDate": latest_date,
            "latestArrivalDateDisplay": freshness["priceDateDisplay"],
            "lastUpdatedDate": latest_date,
            "lastImportedAt": last_imp.isoformat() if isinstance(last_imp, datetime) else None,
            "dataSource": (latest_doc or {}).get("dataSource") or DEFAULT_DATA_SOURCE,
            "dataSourceLabel": (latest_doc or {}).get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
            "priceUnit": PRICE_UNIT,
            "isHistorical": freshness["isHistorical"],
            "isToday": freshness["isToday"],
            "ageDays": freshness["ageDays"],
            "priceFreshnessLabel": freshness["priceFreshnessLabel"],
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_dataset_metadata: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_summary(db=None) -> dict[str, Any]:
    """Return aggregate counts, date range, and freshness for mandi_prices."""
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)
        if not meta["hasData"]:
            return {
                **meta,
                "totalCommodities": 0,
                "totalStates": 0,
                "totalDistricts": 0,
                "totalMarkets": 0,
                "dateRange": {"earliest": None, "latest": None},
            }

        commodities = col.distinct("commodityKey")
        states = col.distinct("stateKey")
        districts = col.distinct("districtKey")
        markets = col.distinct("marketKey")
        return {
            **meta,
            "totalCommodities": len(commodities),
            "totalStates": len(states),
            "totalDistricts": len(districts),
            "totalMarkets": len(markets),
            "dateRange": {
                "earliest": meta["earliestArrivalDate"],
                "latest": meta["latestArrivalDate"],
            },
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_summary: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_crop_ids(db=None) -> set[str]:
    """Return distinct canonical cropIds available in mandi_prices."""
    try:
        target_db = db if db is not None else get_db()
        values = target_db[COLLECTION_NAME].distinct("cropId")
        return {str(v) for v in values if v}
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_crop_ids: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_commodities(
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    search: Optional[str] = None,
    db=None,
) -> dict[str, Any]:
    """Fetch distinct available commodities/crops with summary price ranges and metadata."""
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)

        clauses: list[dict[str, Any]] = []
        for field_key, val in (("stateKey", state), ("districtKey", district), ("marketKey", market)):
            f = _build_text_filter(field_key, val)
            if f:
                clauses.append(f)
        if search and clean_text(search):
            escaped = re.escape(normalize_key(search))
            clauses.append({
                "$or": [
                    {"commodityKey": {"$regex": escaped, "$options": "i"}},
                    {"commodityNormalizedKey": {"$regex": escaped, "$options": "i"}},
                    {"cropId": {"$regex": escaped, "$options": "i"}},
                ]
            })

        query: dict[str, Any] = {"$and": clauses} if clauses else {}
        docs = list(col.find(query).sort("commodityNormalized", ASCENDING))

        grouped: dict[str, dict[str, Any]] = {}
        for doc in docs:
            comm_key = doc.get("commodityKey") or normalize_key(doc.get("commodity"))
            entry = grouped.get(comm_key)
            if entry is None:
                entry = {
                    "commodity": doc.get("commodity"),
                    "commodityNormalized": doc.get("commodityNormalized") or doc.get("commodity"),
                    "cropId": doc.get("cropId"),
                    "recordCount": 0,
                    "_states": set(),
                    "_districts": set(),
                    "_markets": set(),
                    "_varieties": set(),
                    "_grades": set(),
                    "_mins": [],
                    "_maxs": [],
                    "_modals": [],
                    "latestArrivalDate": doc.get("arrivalDate"),
                    "priceUnit": PRICE_UNIT,
                }
                grouped[comm_key] = entry

            entry["recordCount"] += 1
            if doc.get("state"):
                entry["_states"].add(doc["state"])
            if doc.get("district"):
                entry["_districts"].add(doc["district"])
            if doc.get("market"):
                entry["_markets"].add(doc["market"])
            if doc.get("variety"):
                entry["_varieties"].add(doc["variety"])
            if doc.get("grade"):
                entry["_grades"].add(doc["grade"])
            if isinstance(doc.get("minPrice"), (int, float)):
                entry["_mins"].append(float(doc["minPrice"]))
            if isinstance(doc.get("maxPrice"), (int, float)):
                entry["_maxs"].append(float(doc["maxPrice"]))
            if isinstance(doc.get("modalPrice"), (int, float)):
                entry["_modals"].append(float(doc["modalPrice"]))
            if doc.get("arrivalDate") and (
                not entry["latestArrivalDate"] or doc["arrivalDate"] > entry["latestArrivalDate"]
            ):
                entry["latestArrivalDate"] = doc["arrivalDate"]

        commodities = []
        for item in sorted(grouped.values(), key=lambda x: str(x["commodityNormalized"]).lower()):
            modals = item["_modals"]
            commodities.append({
                "commodity": item["commodity"],
                "commodityNormalized": item["commodityNormalized"],
                "cropId": item["cropId"],
                "recordCount": item["recordCount"],
                "stateCount": len(item["_states"]),
                "districtCount": len(item["_districts"]),
                "marketCount": len(item["_markets"]),
                "states": sorted(item["_states"]),
                "varieties": sorted(item["_varieties"]),
                "grades": sorted(item["_grades"]),
                "minPrice": min(item["_mins"]) if item["_mins"] else None,
                "maxPrice": max(item["_maxs"]) if item["_maxs"] else None,
                "avgModalPrice": round(sum(modals) / len(modals), 2) if modals else None,
                "latestArrivalDate": item["latestArrivalDate"],
                "latestArrivalDateDisplay": format_date_display(item["latestArrivalDate"]),
                "priceUnit": PRICE_UNIT,
                "isActualPrice": True,
            })

        return {
            "commodities": commodities,
            "count": len(commodities),
            "metadata": meta,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_commodities: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_locations(
    state: Optional[str] = None,
    district: Optional[str] = None,
    crop: Optional[str] = None,
    db=None,
) -> dict[str, Any]:
    """Fetch available states, districts, and markets optionally filtered by state, district, or crop."""
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)

        clauses: list[dict[str, Any]] = []
        if crop:
            crop_q = _build_crop_query(crop)
            if crop_q:
                clauses.append(crop_q)
        state_q = _build_text_filter("stateKey", state)
        if state_q:
            clauses.append(state_q)
        district_q = _build_text_filter("districtKey", district)
        if district_q:
            clauses.append(district_q)

        query: dict[str, Any] = {"$and": clauses} if clauses else {}
        docs = list(col.find(query, {"state": 1, "district": 1, "market": 1, "arrivalDate": 1}))

        states_set: set[str] = set()
        districts_map: dict[tuple[str, str], dict[str, Any]] = {}
        markets_map: dict[tuple[str, str, str], dict[str, Any]] = {}

        for doc in docs:
            st = doc.get("state") or ""
            dt = doc.get("district") or ""
            mk = doc.get("market") or ""
            ad = doc.get("arrivalDate")
            if st:
                states_set.add(st)
            if st and dt:
                dk = (st, dt)
                if dk not in districts_map:
                    districts_map[dk] = {"state": st, "district": dt, "recordCount": 0}
                districts_map[dk]["recordCount"] += 1
            if st and dt and mk:
                mk_key = (st, dt, mk)
                if mk_key not in markets_map:
                    markets_map[mk_key] = {
                        "state": st,
                        "district": dt,
                        "market": mk,
                        "recordCount": 0,
                        "latestArrivalDate": ad,
                    }
                markets_map[mk_key]["recordCount"] += 1
                if ad and (
                    not markets_map[mk_key]["latestArrivalDate"]
                    or ad > markets_map[mk_key]["latestArrivalDate"]
                ):
                    markets_map[mk_key]["latestArrivalDate"] = ad

        districts_sorted = sorted(districts_map.values(), key=lambda x: (x["state"].lower(), x["district"].lower()))
        markets_sorted = [
            attach_published_coordinates({
                **m,
                "marketId": make_mandi_id(m["state"], m["district"], m["market"]),
            })
            for m in sorted(
                markets_map.values(),
                key=lambda x: (x["state"].lower(), x["district"].lower(), x["market"].lower()),
            )
        ]
        return {
            "states": sorted(states_set, key=str.lower),
            "districts": districts_sorted,
            "districtNames": sorted({d["district"] for d in districts_sorted}, key=str.lower),
            "markets": markets_sorted,
            "metadata": meta,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_locations: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def query_mandi_prices(
    crop: Optional[str] = None,
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    latest_only: bool = False,
    sort_by: str = "arrivalDate",
    order: Optional[str] = None,
    page: int = 1,
    limit: int = 50,
    db=None,
) -> dict[str, Any]:
    """Query mandi_prices with validation, filtering, pagination, and honest freshness metadata."""
    clauses: list[dict[str, Any]] = []
    if crop:
        crop_q = _build_crop_query(crop)
        if crop_q:
            clauses.append(crop_q)

    for field_key, raw_val in (
        ("stateKey", state),
        ("districtKey", district),
        ("marketKey", market),
        ("varietyKey", variety),
        ("gradeKey", grade),
    ):
        f = _build_text_filter(field_key, raw_val)
        if f:
            clauses.append(f)

    if date:
        parsed = parse_arrival_date(date)
        if not parsed:
            raise ValueError(f"Invalid date format '{date}'. Use YYYY-MM-DD or DD/MM/YYYY.")
        clauses.append({"arrivalDate": parsed[0]})
    else:
        date_range: dict[str, str] = {}
        if date_from:
            parsed_from = parse_arrival_date(date_from)
            if not parsed_from:
                raise ValueError(f"Invalid dateFrom format '{date_from}'. Use YYYY-MM-DD or DD/MM/YYYY.")
            date_range["$gte"] = parsed_from[0]
        if date_to:
            parsed_to = parse_arrival_date(date_to)
            if not parsed_to:
                raise ValueError(f"Invalid dateTo format '{date_to}'. Use YYYY-MM-DD or DD/MM/YYYY.")
            date_range["$lte"] = parsed_to[0]
        if date_range:
            clauses.append({"arrivalDate": date_range})

    query: dict[str, Any] = {"$and": clauses} if clauses else {}
    safe_sort = _SAFE_SORT_FIELDS.get(sort_by, "arrivalDate")
    default_order = "desc" if safe_sort in ("arrivalDate", "modalPrice", "minPrice", "maxPrice") else "asc"
    sort_dir = ASCENDING if (order or default_order).lower() == "asc" else DESCENDING
    safe_page = max(1, int(page))
    safe_limit = min(200, max(1, int(limit)))

    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)

        if latest_only:
            all_docs = list(col.find(query).sort([("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)]))
            seen_keys: set[tuple[str, ...]] = set()
            latest_docs: list[dict[str, Any]] = []
            for doc in all_docs:
                slot = (
                    doc.get("stateKey", ""),
                    doc.get("districtKey", ""),
                    doc.get("marketKey", ""),
                    doc.get("commodityKey", ""),
                    doc.get("varietyKey", ""),
                    doc.get("gradeKey", ""),
                )
                if slot in seen_keys:
                    continue
                seen_keys.add(slot)
                latest_docs.append(doc)

            reverse = sort_dir == DESCENDING
            latest_docs.sort(
                key=lambda d: (d.get(safe_sort) is None, d.get(safe_sort) if d.get(safe_sort) is not None else ""),
                reverse=reverse,
            )
            total = len(latest_docs)
            start = (safe_page - 1) * safe_limit
            page_docs = latest_docs[start : start + safe_limit]
        else:
            total = col.count_documents(query)
            cursor = (
                col.find(query)
                .sort([(safe_sort, sort_dir), ("market", ASCENDING), ("commodityNormalized", ASCENDING)])
                .skip((safe_page - 1) * safe_limit)
                .limit(safe_limit)
            )
            page_docs = list(cursor)

        prices = [_serialize_mandi_doc(d) for d in page_docs]
        total_pages = (total + safe_limit - 1) // safe_limit if total > 0 else 0

        # Compute result-level latest date accurately for this filtered view
        result_latest_date = max((p["arrivalDate"] for p in prices if p.get("arrivalDate")), default=None)
        result_freshness = build_freshness_info(result_latest_date or meta["latestArrivalDate"])

        message = None
        if not meta["hasData"]:
            message = "No AGMARKNET mandi price records have been imported yet."
        elif not prices:
            message = "No actual AGMARKNET mandi price records matched the selected filters."

        return {
            "prices": prices,
            "pagination": {
                "page": safe_page,
                "limit": safe_limit,
                "total": int(total),
                "totalPages": int(total_pages),
            },
            "metadata": {
                **meta,
                "filteredLatestArrivalDate": result_latest_date,
                "filteredLatestArrivalDateDisplay": format_date_display(result_latest_date),
                "filteredFreshnessLabel": result_freshness["priceFreshnessLabel"] if prices else meta["priceFreshnessLabel"],
                "hasMatchingRecords": total > 0,
            },
            "message": message,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in query_mandi_prices: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def _pick_primary_variety_record(docs: list[dict[str, Any]], quality_grade: str = "B") -> dict[str, Any]:
    """Select an actual reported record deterministically (never averages or invents a price)."""
    if len(docs) == 1:
        return docs[0]

    def score(doc: dict[str, Any]) -> tuple[int, int, float, str]:
        has_modal = 1 if isinstance(doc.get("modalPrice"), (int, float)) and doc["modalPrice"] > 0 else 0
        grade_text = normalize_key(doc.get("grade"))
        comm_text = normalize_key(doc.get("commodity"))
        if quality_grade == "A":
            grade_match = 3 if ("grade a" in grade_text or "range-1" in grade_text or "fine" in comm_text) else (2 if "faq" in grade_text else 1)
        elif quality_grade == "C":
            grade_match = 3 if ("local" in grade_text or "range-2" in grade_text) else (2 if "faq" in grade_text else 1)
        else:
            grade_match = 3 if "faq" in grade_text else (2 if "local" in grade_text else 1)
        modal_val = float(doc["modalPrice"]) if has_modal else float(doc.get("minPrice") or 0)
        return (has_modal, grade_match, modal_val, normalize_key(doc.get("variety")))

    return max(docs, key=score)


def get_latest_mandi_price(
    crop: str,
    market: Optional[str] = None,
    state: Optional[str] = None,
    district: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    include_demo_fallback: bool = False,
    db=None,
) -> Optional[dict[str, Any]]:
    """Fetch the latest available actual mandi price record(s) for a crop and optional market."""
    if not clean_text(crop):
        raise ValueError("Query parameter 'crop' (or 'commodity'/'cropId') is required.")

    clauses: list[dict[str, Any]] = [_build_crop_query(crop)]
    for field_key, raw_val in (
        ("marketKey", market),
        ("stateKey", state),
        ("districtKey", district),
        ("varietyKey", variety),
        ("gradeKey", grade),
    ):
        f = _build_text_filter(field_key, raw_val)
        if f:
            clauses.append(f)

    query = {"$and": clauses}
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        latest_doc = col.find_one(query, sort=[("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)])
        if not latest_doc:
            if not include_demo_fallback:
                return None
            demo = resolve_market_price(
                crop=crop,
                variety=variety,
                state=state,
                district=district,
                market=market,
                include_demo_fallback=True,
                db=target_db,
            )
            if not demo:
                return None
            return {
                "price": demo,
                "allMatchingVarieties": [demo],
                "lastUpdatedDate": None,
                "lastImportedAt": None,
                "dataSource": demo["priceSource"],
                "dataSourceLabel": demo["source"],
                "priceUnit": PRICE_UNIT,
                "priceType": "DEMO",
                "isActualPrice": False,
                "isDemoFallback": True,
                "isDemoPrice": True,
                "isHistorical": False,
                "priceFreshnessLabel": DEMO_TOOLTIP_TEXT,
                "generatedAt": demo["generatedAt"],
                "disclaimer": demo["disclaimer"],
            }

        latest_date = latest_doc["arrivalDate"]
        same_date_docs = list(col.find({"$and": [*clauses, {"arrivalDate": latest_date}]}))
        primary_doc = _pick_primary_variety_record(same_date_docs, quality_grade="B")
        meta = get_mandi_dataset_metadata(db=target_db)
        primary_serialized = _serialize_mandi_doc(primary_doc)
        return {
            "price": primary_serialized,
            "allMatchingVarieties": [_serialize_mandi_doc(d) for d in same_date_docs],
            "lastUpdatedDate": latest_date,
            "lastImportedAt": meta["lastImportedAt"],
            "dataSource": primary_serialized["dataSource"],
            "dataSourceLabel": primary_serialized["dataSourceLabel"],
            "priceUnit": PRICE_UNIT,
            "priceType": "REAL",
            "isActualPrice": True,
            "isDemoFallback": False,
            "isDemoPrice": False,
            "isHistorical": primary_serialized["isHistorical"],
            "priceFreshnessLabel": primary_serialized["priceFreshnessLabel"],
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_latest_mandi_price: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def infer_crop_category(crop_id: str, commodity_name: str = "") -> str:
    if crop_id in _COMMODITY_CATEGORY_MAP:
        return _COMMODITY_CATEGORY_MAP[crop_id]
    text = f"{crop_id} {commodity_name}".lower()
    if any(k in text for k in ("tomato", "onion", "potato", "carrot", "cauliflower", "radish", "turnip", "pea", "cabbage", "brinjal", "chilli")):
        return "Vegetable"
    if any(k in text for k in ("apple", "banana", "mango", "grape", "orange", "papaya")):
        return "Fruit"
    if any(k in text for k in ("gram", "dal", "lentil", "tur", "moong", "urad", "arhar")):
        return "Pulse"
    if any(k in text for k in ("groundnut", "soybean", "mustard", "sunflower", "sesame")):
        return "Oilseed"
    if any(k in text for k in ("cotton", "sugarcane", "jute", "tobacco")):
        return "Commercial Crop"
    return "Grain"


def build_crop_profile_from_mandi(
    crop_id: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Construct a NeuralRoots-compatible crop metadata profile for non-seeded mandi commodities."""
    first = records[0]
    name = first.get("commodityNormalized") or first.get("commodity") or crop_id.replace("-", " ").title()
    category = infer_crop_category(crop_id, name)
    defaults = _CATEGORY_DEFAULTS.get(category, _CATEGORY_DEFAULTS["Grain"])

    modal_prices = [float(r["modalPrice"]) for r in records if isinstance(r.get("modalPrice"), (int, float)) and r["modalPrice"] > 0]
    min_prices = [float(r["minPrice"]) for r in records if isinstance(r.get("minPrice"), (int, float)) and r["minPrice"] > 0]
    max_prices = [float(r["maxPrice"]) for r in records if isinstance(r.get("maxPrice"), (int, float)) and r["maxPrice"] > 0]
    ref_price = round(sum(modal_prices) / len(modal_prices)) if modal_prices else round(min_prices[0]) if min_prices else 0
    low = min(min_prices) if min_prices else ref_price
    high = max(max_prices) if max_prices else ref_price

    # Do NOT fabricate upward/downward future trends without multi-day historical data
    distinct_dates = sorted({r["arrivalDate"] for r in records if r.get("arrivalDate")})
    price_history = [
        {"day": format_date_display(d), "date": d, "price": ref_price, "type": "agmarknet_actual"}
        for d in distinct_dates
    ]

    return {
        "id": crop_id,
        "name": name,
        "category": category,
        "defaultUnit": "kg" if category in ("Vegetable", "Fruit") else "quintals",
        "referencePricePerQuintal": ref_price,
        "typicalRange": [low, high],
        "shelfLifeDays": defaults["shelfLifeDays"],
        "dailySpoilageRate": defaults["dailySpoilageRate"],
        "storageCostPerQuintalPerDay": defaults["storageCostPerQuintalPerDay"],
        "trendDirection": "steady",
        "trend7DayPct": 0.0,
        "waitGainPerDayPct": 0.0,
        "peakWaitDay": 0,
        "priceHistory": price_history,
        "tip": f"Prices shown are actual AGMARKNET mandi rates ({PRICE_UNIT}); transport and handling costs are estimates.",
        "isCustom": False,
        "isMandiDerivedProfile": True,
        "trendBasis": "insufficient_history" if len(distinct_dates) < 2 else "historical_records",
    }


def _extract_location_tokens(location: str) -> list[str]:
    parts = re.split(r"[,;/|\n]+", location or "")
    tokens = [normalize_key(p) for p in parts if len(normalize_key(p)) >= 2]
    full = normalize_key(location)
    if full and full not in tokens:
        tokens.append(full)
    return tokens


def _matches_token(candidate_key: str, tokens: list[str]) -> bool:
    if not candidate_key:
        return False
    for tok in tokens:
        if tok == candidate_key:
            return True
        if len(tok) >= 3 and (tok in candidate_key or (len(candidate_key) >= 4 and candidate_key in tok)):
            return True
    return False


def find_matching_mandi_markets(
    crop_id: str,
    location: str,
    quality_grade: str = "B",
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    arrival_date: Optional[str] = None,
    include_all_locations: bool = False,
    cost_params: Optional[dict[str, Any]] = None,
    db=None,
) -> dict[str, Any]:
    """Retrieve and match actual mandi price records for a crop and farmer location.

    Returns dict containing:
      - matched: bool
      - locationMatchLevel: "market" | "district" | "state" | "all_locations" | "none"
      - markets: list of market dicts grounded in real AGMARKNET prices
      - recordsUsed: raw matching docs
      - availableLocationsForCrop: list of readable locations where real records exist
      - metadata: freshness/source summary
      - warnings: list[str]
    """
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)
        if not meta["hasData"]:
            return {
                "matched": False,
                "locationMatchLevel": "none",
                "markets": [],
                "recordsUsed": [],
                "availableLocationsForCrop": [],
                "metadata": meta,
                "warnings": ["No AGMARKNET mandi price records imported in MongoDB yet."],
            }

        clauses: list[dict[str, Any]] = [_build_crop_query(crop_id)]
        if arrival_date:
            parsed_d = parse_arrival_date(arrival_date)
            if not parsed_d:
                raise ValueError(f"Invalid date format '{arrival_date}'. Use YYYY-MM-DD or DD/MM/YYYY.")
            clauses.append({"arrivalDate": parsed_d[0]})

        all_crop_docs = list(col.find({"$and": clauses}).sort("arrivalDate", DESCENDING))
        soft_warnings: list[str] = []
        if all_crop_docs and variety:
            v_compact = re.sub(r"[^a-z0-9]+", "", normalize_key(variety))
            matched_var = [
                d for d in all_crop_docs
                if v_compact and v_compact in re.sub(r"[^a-z0-9]+", "", d.get("varietyKey", ""))
            ]
            if matched_var:
                all_crop_docs = matched_var
            else:
                soft_warnings.append(
                    f"No exact AGMARKNET variety match for '{variety}'; showing available reported varieties."
                )
        if all_crop_docs and grade:
            g_compact = re.sub(r"[^a-z0-9]+", "", normalize_key(grade))
            matched_grade = [
                d for d in all_crop_docs
                if g_compact and g_compact in re.sub(r"[^a-z0-9]+", "", d.get("gradeKey", ""))
            ]
            if matched_grade:
                all_crop_docs = matched_grade
            else:
                soft_warnings.append(
                    f"No exact AGMARKNET grade match for '{grade}'; showing available reported grades."
                )
        if not all_crop_docs:
            return {
                "matched": False,
                "locationMatchLevel": "none",
                "markets": [],
                "recordsUsed": [],
                "availableLocationsForCrop": [],
                "metadata": meta,
                "warnings": [f"No AGMARKNET records found for crop '{crop_id}'."],
            }

        available_locs = sorted({
            f"{d['district']}, {d['state']}" for d in all_crop_docs if d.get("district") and d.get("state")
        })

        # Explicit state/district/market query parameters take priority
        filtered_docs = list(all_crop_docs)
        explicit_used = False
        if state:
            sk = normalize_key(state)
            filtered_docs = [d for d in filtered_docs if sk in d.get("stateKey", "")]
            explicit_used = True
        if district:
            dk = normalize_key(district)
            filtered_docs = [d for d in filtered_docs if dk in d.get("districtKey", "")]
            explicit_used = True
        if market:
            mk = normalize_key(market)
            filtered_docs = [d for d in filtered_docs if mk in d.get("marketKey", "")]
            explicit_used = True

        tokens = _extract_location_tokens(location)
        location_match_level = "none"
        selected_docs: list[dict[str, Any]] = []

        if explicit_used:
            if filtered_docs:
                selected_docs = filtered_docs
                location_match_level = "market" if market else ("district" if district else "state")
        elif include_all_locations:
            selected_docs = all_crop_docs
            location_match_level = "all_locations"
        else:
            # Tier 1: exact district or market match
            market_matches = [d for d in all_crop_docs if _matches_token(d.get("marketKey", ""), tokens)]
            district_matches = [d for d in all_crop_docs if _matches_token(d.get("districtKey", ""), tokens)]
            state_matches = [d for d in all_crop_docs if _matches_token(d.get("stateKey", ""), tokens)]

            # If user specified both district AND state (e.g. "Prakasam, Andhra Pradesh"), narrow state by district
            if district_matches and state_matches:
                narrowed = [d for d in district_matches if d in state_matches]
                selected_docs = narrowed or district_matches
                location_match_level = "district"
            elif market_matches and not district_matches:
                selected_docs = market_matches
                location_match_level = "market"
            elif district_matches:
                selected_docs = district_matches
                location_match_level = "district"
            elif state_matches:
                selected_docs = state_matches
                location_match_level = "state"

        if not selected_docs:
            return {
                "matched": False,
                "locationMatchLevel": "none",
                "markets": [],
                "recordsUsed": [],
                "availableLocationsForCrop": available_locs,
                "metadata": meta,
                "warnings": [
                    f"No AGMARKNET records matched location '{location}' for '{crop_id}'. "
                    f"Available locations: {', '.join(available_locs[:6])}."
                ],
            }

        # Group by (stateKey, districtKey, marketKey), taking latest arrivalDate per market
        by_market: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for doc in selected_docs:
            key = (doc.get("stateKey", ""), doc.get("districtKey", ""), doc.get("marketKey", ""))
            by_market.setdefault(key, []).append(doc)

        params = {**DEFAULT_MANDI_COST_PARAMS, **(cost_params or {})}
        per_market_distances = (cost_params or {}).get("marketDistances") or {}
        warnings: list[str] = list(soft_warnings)
        markets_out: list[dict[str, Any]] = []
        used_docs: list[dict[str, Any]] = []

        for (_sk, _dk, _mk), docs in sorted(by_market.items()):
            latest_date = max(d["arrivalDate"] for d in docs if d.get("arrivalDate"))
            latest_docs = [d for d in docs if d.get("arrivalDate") == latest_date]
            primary = _pick_primary_variety_record(latest_docs, quality_grade=quality_grade)
            used_docs.append(primary)

            modal_price = primary.get("modalPrice")
            min_price = primary.get("minPrice")
            max_price = primary.get("maxPrice")

            if isinstance(modal_price, (int, float)) and modal_price > 0:
                ref_price = float(modal_price)
                price_basis = "modal_price"
                is_modal_fallback = False
            elif isinstance(min_price, (int, float)) and min_price > 0:
                ref_price = float(min_price)
                price_basis = "min_price_fallback"
                is_modal_fallback = True
                warnings.append(
                    f"{primary['market']}: Modal price missing; using reported min price (₹{min_price:g}/q) instead of inventing a price."
                )
            elif isinstance(max_price, (int, float)) and max_price > 0:
                ref_price = float(max_price)
                price_basis = "max_price_fallback"
                is_modal_fallback = True
                warnings.append(
                    f"{primary['market']}: Modal price missing; using reported max price (₹{max_price:g}/q) instead of inventing a price."
                )
            else:
                continue

            market_id = make_mandi_id(primary["state"], primary["district"], primary["market"])

            # Never fabricate distance or transport when neither farmer nor verified origin coords provide it
            override_dist = per_market_distances.get(market_id) or per_market_distances.get(primary["market"])
            if override_dist is not None:
                distance_km: Optional[float] = max(0.0, float(override_dist))
                distance_is_estimated = False
            elif (cost_params or {}).get("distanceKm") is not None:
                distance_km = max(0.0, float(cost_params["distanceKm"]))
                distance_is_estimated = False
            else:
                distance_km = None
                distance_is_estimated = False

            freshness = build_freshness_info(latest_date)
            varieties_summary = [
                {
                    "commodity": d.get("commodity"),
                    "variety": d.get("variety"),
                    "grade": d.get("grade"),
                    "minPrice": d.get("minPrice"),
                    "maxPrice": d.get("maxPrice"),
                    "modalPrice": d.get("modalPrice"),
                    "arrivalDate": d.get("arrivalDate"),
                    "arrivalDateDisplay": format_date_display(d.get("arrivalDate")),
                }
                for d in latest_docs
            ]

            highlights = [
                f"Actual AGMARKNET {price_basis.replace('_', ' ')} ({freshness['priceDateDisplay']})",
                f"Variety: {primary.get('variety')} | Grade: {primary.get('grade')}",
            ]
            if len(latest_docs) > 1:
                highlights.append(f"{len(latest_docs)} varieties/grades reported on {freshness['priceDateDisplay']}")

            markets_out.append(attach_published_coordinates({
                "id": market_id,
                "name": primary["market"],
                "location": f"{primary['district']}, {primary['state']}",
                "state": primary["state"],
                "district": primary["district"],
                "market": primary["market"],
                "type": "Regional APMC" if "apmc" in primary["market"].lower() else "Mandi Market",
                "commodity": primary.get("commodity"),
                "commodityNormalized": primary.get("commodityNormalized"),
                "variety": primary.get("variety"),
                "grade": primary.get("grade"),
                "availableVarieties": varieties_summary,
                "distanceKm": distance_km,
                "distanceIsEstimated": distance_is_estimated,
                "transportPerKmPerQuintal": float(params["transportPerKmPerQuintal"]),
                "transportBaseFee": float(params["transportBaseFee"]),
                "loadingPerQuintal": float(params["loadingPerQuintal"]),
                "unloadingPerQuintal": float(params["unloadingPerQuintal"]),
                "marketFeeRate": float(params["marketFeeRate"]),
                "otherCosts": float(params["otherCosts"]),
                "demandLevel": None,
                "paymentSpeed": None,
                "highlights": highlights,
                # Price facts (never fabricated)
                "referenceModalPrice": ref_price,
                "minPrice": min_price,
                "maxPrice": max_price,
                "modalPrice": modal_price,
                "priceUnit": PRICE_UNIT,
                "priceBasis": price_basis,
                "priceType": "actual",
                "isModalFallback": is_modal_fallback,
                "priceDate": latest_date,
                "priceDateDisplay": freshness["priceDateDisplay"],
                "isActualPrice": True,
                "isDemoPrice": False,
                "isDemoFallback": False,
                "isDirectoryOnly": False,
                "isToday": freshness["isToday"],
                "isHistorical": freshness["isHistorical"],
                "ageDays": freshness["ageDays"],
                "priceFreshnessLabel": freshness["priceFreshnessLabel"],
                "dataSource": primary.get("dataSource") or DEFAULT_DATA_SOURCE,
                "dataSourceLabel": primary.get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
                "costSource": "farmer_adjusted_estimates" if cost_params else "estimated_defaults_no_distance",
                "dataWarnings": primary.get("dataWarnings") or [],
            }))

        return {
            "matched": len(markets_out) > 0,
            "locationMatchLevel": location_match_level if markets_out else "none",
            "markets": markets_out,
            "recordsUsed": used_docs,
            "availableLocationsForCrop": available_locs,
            "metadata": meta,
            "warnings": warnings,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in find_matching_mandi_markets: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def calculate_mandi_market_breakdown(
    market_entry: dict[str, Any],
    crop_profile: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days: float = 0,
    cost_params: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compute gross revenue and net earnings using the actual mandi price without factor distortion."""
    quantity_quintals = max(0.1, to_quintals(crop_input.get("quantity", 0), crop_input.get("unit", "quintals")))
    wait = max(0.0, float(wait_days or 0))
    storage_type = crop_input.get("storageAvailability") or "basic"
    cp = cost_params or {}

    # Preserve exact reported modal (or flagged fallback) price per quintal — NO fake multipliers
    price_per_quintal = js_round(market_entry["referenceModalPrice"])
    gross_revenue = js_round(price_per_quintal * quantity_quintals)

    raw_dist = market_entry.get("distanceKm")
    has_distance = isinstance(raw_dist, (int, float)) and raw_dist > 0
    if cp.get("transportCost") is not None:
        transport_cost_val: Optional[int] = max(0, js_round(float(cp["transportCost"])))
    elif has_distance:
        transport_cost_val = js_round(
            market_entry["transportBaseFee"]
            + float(raw_dist) * market_entry["transportPerKmPerQuintal"] * quantity_quintals
        )
    else:
        transport_cost_val = None
    transport_cost_calc = transport_cost_val if transport_cost_val is not None else 0

    loading_per_q = float(cp.get("loadingPerQuintal", market_entry["loadingPerQuintal"]))
    unloading_per_q = float(cp.get("unloadingPerQuintal", market_entry.get("unloadingPerQuintal", 0)))
    loading_cost = max(0, js_round(loading_per_q * quantity_quintals))
    unloading_cost = max(0, js_round(unloading_per_q * quantity_quintals))

    fee_rate = float(cp.get("marketFeeRate", market_entry["marketFeeRate"]))
    market_fees = max(0, js_round(gross_revenue * fee_rate))

    if cp.get("storageCost") is not None:
        storage_cost = max(0, js_round(float(cp["storageCost"])))
    else:
        storage_per_day = crop_profile["storageCostPerQuintalPerDay"].get(storage_type, 0)
        storage_cost = max(0, js_round(storage_per_day * quantity_quintals * wait))

    safe_dist = float(raw_dist) if has_distance else 0.0
    transit_spoilage_rate = (
        min(0.04, safe_dist * 0.00022)
        if crop_profile["category"] in ("Vegetable", "Fruit")
        else min(0.01, safe_dist * 0.00004)
    )
    storage_spoilage_rate = crop_profile["dailySpoilageRate"].get(storage_type, 0.002) * wait
    combined_spoilage_pct = (transit_spoilage_rate + storage_spoilage_rate) * 100.0
    spoilage_loss = max(0, js_round(gross_revenue * (combined_spoilage_pct / 100.0)))

    other_costs = max(0, js_round(float(cp.get("otherCosts", market_entry.get("otherCosts", 0)) or 0)))

    total_expenses = (
        transport_cost_calc
        + loading_cost
        + unloading_cost
        + market_fees
        + storage_cost
        + spoilage_loss
        + other_costs
    )
    net_proceeds = js_round(gross_revenue - total_expenses)
    net_per_quintal = js_round(net_proceeds / quantity_quintals)

    return {
        **market_entry,
        "pricePerQuintal": price_per_quintal,
        "pricePerKg": js_to_fixed(price_per_quintal / 100.0, 2),
        "quantityQuintals": quantity_quintals,
        "grossRevenue": gross_revenue,
        "transportCost": transport_cost_val,
        "loadingCost": loading_cost,
        "unloadingCost": unloading_cost,
        "marketFees": market_fees,
        "storageCost": storage_cost,
        "otherCosts": other_costs,
        "spoilagePct": js_to_fixed(combined_spoilage_pct, 1),
        "spoilageLoss": spoilage_loss,
        "totalExpenses": total_expenses,
        "netProceeds": net_proceeds,
        "netPerQuintal": net_per_quintal,
        "waitDays": wait,
        "expenseRatioPct": js_to_fixed((total_expenses / gross_revenue) * 100.0, 1) if gross_revenue > 0 else 0,
    }


def compare_mandi_markets(
    markets: list[dict[str, Any]],
    crop_profile: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days: float = 0,
    sort_by: str = "netProceeds",
    market_type: str = "All",
    cost_params: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Compute breakdown for each mandi market and rank strictly by netProceeds descending."""
    results = [
        calculate_mandi_market_breakdown(m, crop_profile, crop_input, wait_days=wait_days, cost_params=cost_params)
        for m in markets
    ]
    ranked_by_net = sorted(results, key=lambda x: x["netProceeds"], reverse=True)
    ranked = [{**item, "netRank": idx + 1} for idx, item in enumerate(ranked_by_net)]

    if market_type and market_type != "All":
        ranked = [m for m in ranked if m.get("type") == market_type]

    if sort_by == "distanceKm":
        ranked = sorted(
            ranked,
            key=lambda x: (
                0 if isinstance(x.get("distanceKm"), (int, float)) and x["distanceKm"] > 0 else 1,
                float(x["distanceKm"]) if isinstance(x.get("distanceKm"), (int, float)) and x["distanceKm"] > 0 else float("inf"),
            ),
        )
    elif sort_by == "pricePerQuintal":
        ranked = sorted(ranked, key=lambda x: x["pricePerQuintal"], reverse=True)

    return ranked


def build_mapped_demo_markets(
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    excluded_match_keys: Optional[set[str]] = None,
    wait_days: float = 0,
    cost_params: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Build deterministic demo fallback records for the 23 verified coordinate-backed mandis.

    NEVER overwrites an actual AGMARKNET market in excluded_match_keys.
    NEVER fabricates distances or transport costs.
    """
    excluded = excluded_match_keys or set()
    ref_price = crop.get("referencePricePerQuintal")
    typical_range = crop.get("typicalRange")
    crop_id = crop.get("id") or crop_input.get("cropId")
    crop_name = crop.get("name") or crop_id
    out: list[dict[str, Any]] = []

    for entry in PUBLISHED_MANDI_COORDINATES:
        mkey = make_mandi_match_key(entry["state"], entry["district"], entry["market"])
        if mkey in excluded:
            continue
        demo_obj = generate_deterministic_demo_price(
            crop=crop_id,
            variety=crop_input.get("variety"),
            state=entry["state"],
            district=entry["district"],
            market=entry["market"],
            reference_price=ref_price,
            typical_range=typical_range,
        )
        demo_price = demo_obj["pricePerQuintal"]
        loading_per_q, fee_rate = compute_demo_cost_meta(entry)
        st_slug = "ts" if entry["state"] == "Telangana" else "ap"
        slug = normalize_mandi_key(entry["market"]).replace(" ", "-")
        raw_entry = {
            "id": f"demo-{st_slug}-{slug}",
            "name": entry["market"],
            "market": entry["market"],
            "district": entry["district"],
            "state": entry["state"],
            "location": f"{entry['district']}, {entry['state']}",
            "type": "Regional APMC" if entry["market"].lower().endswith("apmc") else None,
            "commodity": crop_name,
            "commodityNormalized": crop_name,
            "distanceKm": None,
            "distanceIsEstimated": False,
            "transportPerKmPerQuintal": 0.0,
            "transportBaseFee": 0.0,
            "loadingPerQuintal": loading_per_q,
            "unloadingPerQuintal": 0.0,
            "marketFeeRate": fee_rate,
            "otherCosts": 0.0,
            "demandLevel": None,
            "paymentSpeed": None,
            "highlights": [],
            "referenceModalPrice": float(demo_price),
            "variety": demo_obj["variety"],
            "minPrice": demo_obj["minPrice"],
            "maxPrice": demo_obj["maxPrice"],
            "modalPrice": demo_obj["modalPrice"],
            "availableQuantityQuintals": demo_obj["availableQuantityQuintals"],
            "priceUnit": PRICE_UNIT,
            "priceBasis": "deterministic_demo",
            "priceType": "demo",
            "dataSourceClassification": "DEMO",
            "isModalFallback": False,
            "isActualPrice": False,
            "isDemoPrice": True,
            "isDemoFallback": True,
            "isMappedDemo": True,
            "isDirectoryOnly": False,
            "arrivalDate": demo_obj["arrivalDate"],
            "priceDate": demo_obj["priceDate"],
            "priceDateDisplay": demo_obj["priceDateDisplay"],
            "isToday": False,
            "isHistorical": False,
            "priceFreshnessLabel": DEMO_TOOLTIP_TEXT,
            "dataSource": demo_obj["priceSource"],
            "dataSourceLabel": demo_obj["source"],
            "generatedAt": demo_obj["generatedAt"],
            "disclaimer": demo_obj["disclaimer"],
            "costSource": "demo_estimates_no_distance",
            "latitude": entry["latitude"],
            "longitude": entry["longitude"],
            "coordinateSource": entry["coordinateSource"],
            "coordinateSourceUrl": entry["coordinateSourceUrl"],
            "coordinateProvenance": entry["coordinateProvenance"],
            "hasCoordinates": True,
        }
        out.append(calculate_mandi_market_breakdown(raw_entry, crop, crop_input, wait_days=wait_days, cost_params=cost_params))

    out.sort(key=lambda x: x["netProceeds"], reverse=True)
    return [{**item, "netRank": idx + 1} for idx, item in enumerate(out)]


def get_unified_mandi_directory(
    state: Optional[str] = None,
    district: Optional[str] = None,
    crop: Optional[str] = None,
    include_unmapped: bool = True,
    include_demo_fallback: bool = False,
    db=None,
) -> dict[str, Any]:
    """Return unified directory merging the 23 verified mapped yards, 9 unmapped AP yards, and DB records."""
    try:
        target_db = db if db is not None else get_db()
        col = target_db[COLLECTION_NAME]
        meta = get_mandi_dataset_metadata(db=target_db)

        clauses: list[dict[str, Any]] = []
        if crop:
            crop_q = _build_crop_query(crop)
            if crop_q:
                clauses.append(crop_q)
        if state:
            sf = _build_text_filter("stateKey", state)
            if sf:
                clauses.append(sf)
        if district:
            df_q = _build_text_filter("districtKey", district)
            if df_q:
                clauses.append(df_q)

        query: dict[str, Any] = {"$and": clauses} if clauses else {}
        price_docs = list(col.find(query).sort([("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)]))

        by_mandi: dict[str, list[dict[str, Any]]] = {}
        for d in price_docs:
            key = make_mandi_match_key(d.get("state"), d.get("district"), d.get("market"))
            by_mandi.setdefault(key, []).append(d)

        base_entries = get_base_directory_entries(state=state, district=district)
        result_map: dict[str, dict[str, Any]] = {}

        for entry in base_entries:
            key = entry["mandiKey"]
            demo_fields: dict[str, Any] = {}
            if include_demo_fallback:
                demo_obj = generate_deterministic_demo_price(
                    crop=crop or "wheat",
                    state=entry.get("state"),
                    district=entry.get("district"),
                    market=entry.get("market"),
                )
                demo_fields = {
                    "commodity": demo_obj["crop"],
                    "commodityNormalized": demo_obj["crop"],
                    "variety": demo_obj["variety"],
                    "minPrice": demo_obj["minPrice"],
                    "maxPrice": demo_obj["maxPrice"],
                    "modalPrice": demo_obj["modalPrice"],
                    "availableQuantityQuintals": demo_obj["availableQuantityQuintals"],
                    "pricePerQuintal": demo_obj["pricePerQuintal"],
                    "priceDate": demo_obj["priceDate"],
                    "priceDateDisplay": demo_obj["priceDateDisplay"],
                    "arrivalDate": demo_obj["arrivalDate"],
                    "priceType": "DEMO",
                    "dataSourceClassification": "DEMO",
                    "isDemoPrice": True,
                    "isDemoFallback": True,
                    "priceSource": demo_obj["priceSource"],
                    "source": demo_obj["source"],
                    "dataSource": demo_obj["priceSource"],
                    "dataSourceLabel": demo_obj["source"],
                    "priceFreshnessLabel": DEMO_TOOLTIP_TEXT,
                    "generatedAt": demo_obj["generatedAt"],
                    "disclaimer": demo_obj["disclaimer"],
                }
            result_map[key] = {
                **entry,
                "marketId": make_mandi_id(entry["state"], entry["district"], entry["market"]),
                "commodity": demo_fields.get("commodity"),
                "commodityNormalized": demo_fields.get("commodityNormalized"),
                "variety": demo_fields.get("variety"),
                "grade": None,
                "minPrice": demo_fields.get("minPrice"),
                "maxPrice": demo_fields.get("maxPrice"),
                "modalPrice": demo_fields.get("modalPrice"),
                "availableQuantityQuintals": demo_fields.get("availableQuantityQuintals"),
                "pricePerQuintal": demo_fields.get("pricePerQuintal"),
                "priceUnit": PRICE_UNIT,
                "arrivalDate": demo_fields.get("arrivalDate"),
                "priceDate": demo_fields.get("priceDate"),
                "priceDateDisplay": demo_fields.get("priceDateDisplay"),
                "dataSourceClassification": demo_fields.get("dataSourceClassification"),
                "distanceKm": None,
                "isToday": False,
                "isHistorical": False,
                "priceFreshnessLabel": demo_fields.get(
                    "priceFreshnessLabel",
                    "Directory entry — no actual price reported for this selection",
                ),
                "dataSource": demo_fields.get("dataSource", "directory"),
                "dataSourceLabel": demo_fields.get("dataSourceLabel", "Verified Mandi Directory"),
                "availableCommodities": [],
                "priceRecordCount": 0,
                "priceType": demo_fields.get("priceType", "directory"),
                "isDemoPrice": demo_fields.get("isDemoPrice", False),
                "isDemoFallback": demo_fields.get("isDemoFallback", False),
                "priceSource": demo_fields.get("priceSource"),
                "source": demo_fields.get("source"),
                "generatedAt": demo_fields.get("generatedAt"),
                "disclaimer": demo_fields.get("disclaimer"),
            }

        for key, docs in by_mandi.items():
            latest_date = max(d["arrivalDate"] for d in docs if d.get("arrivalDate"))
            latest_docs = [d for d in docs if d.get("arrivalDate") == latest_date]
            primary = _pick_primary_variety_record(latest_docs, quality_grade="B")
            freshness = build_freshness_info(latest_date)
            comms = sorted({d.get("commodityNormalized") or d.get("commodity") for d in docs if d.get("commodity")})
            modal = primary.get("modalPrice")
            min_p = primary.get("minPrice")
            max_p = primary.get("maxPrice")
            ref_price = modal if isinstance(modal, (int, float)) and modal > 0 else (min_p if isinstance(min_p, (int, float)) and min_p > 0 else max_p)

            base = result_map.get(key)
            base_id = base["id"] if base else make_mandi_id(primary["state"], primary["district"], primary["market"])
            enriched = attach_published_coordinates({
                "id": base_id,
                "marketId": make_mandi_id(primary["state"], primary["district"], primary["market"]),
                "mandiKey": key,
                "name": primary["market"],
                "market": primary["market"],
                "district": primary["district"],
                "state": primary["state"],
                "location": f"{primary['district']}, {primary['state']}",
                "type": "Regional APMC" if "apmc" in primary["market"].lower() else (base.get("type") if base else "Mandi Market"),
                "inAgmarknetDirectory": True,
                "commodity": primary.get("commodity"),
                "commodityNormalized": primary.get("commodityNormalized"),
                "variety": primary.get("variety"),
                "grade": primary.get("grade"),
                "minPrice": min_p,
                "maxPrice": max_p,
                "modalPrice": modal,
                "pricePerQuintal": ref_price,
                "priceUnit": PRICE_UNIT,
                "priceDate": latest_date,
                "priceDateDisplay": freshness["priceDateDisplay"],
                "distanceKm": None,
                "isActualPrice": True,
                "isDemoPrice": False,
                "isDemoFallback": False,
                "isDirectoryOnly": False,
                "priceType": "actual",
                "isToday": freshness["isToday"],
                "isHistorical": freshness["isHistorical"],
                "ageDays": freshness["ageDays"],
                "priceFreshnessLabel": freshness["priceFreshnessLabel"],
                "dataSource": primary.get("dataSource") or DEFAULT_DATA_SOURCE,
                "dataSourceLabel": primary.get("dataSourceLabel") or DEFAULT_DATA_SOURCE_LABEL,
                "availableCommodities": comms,
                "priceRecordCount": len(docs),
            })
            result_map[key] = enriched

        all_states_set: set[str] = set()
        state_districts: dict[str, set[str]] = {}
        for entry in get_base_directory_entries():
            all_states_set.add(entry["state"])
            state_districts.setdefault(entry["state"], set()).add(entry["district"])
        for d in col.find({}, {"state": 1, "district": 1}):
            if d.get("state"):
                all_states_set.add(d["state"])
                if d.get("district"):
                    state_districts.setdefault(d["state"], set()).add(d["district"])

        markets_all = list(result_map.values())
        if not include_unmapped:
            markets_all = [m for m in markets_all if m.get("hasCoordinates")]

        markets_all.sort(
            key=lambda m: (
                0 if m.get("isActualPrice") else 1,
                0 if m.get("hasCoordinates") else 1,
                str(m.get("state") or "").lower(),
                str(m.get("district") or "").lower(),
                str(m.get("market") or "").lower(),
            )
        )

        mapped_count = sum(1 for m in markets_all if m.get("hasCoordinates"))
        unmapped_count = len(markets_all) - mapped_count
        actual_count = sum(1 for m in markets_all if m.get("isActualPrice"))
        directory_only_count = len(markets_all) - actual_count

        return {
            "markets": markets_all,
            "states": sorted(all_states_set, key=str.lower),
            "districtsByState": {st: sorted(dts, key=str.lower) for st, dts in sorted(state_districts.items())},
            "counts": {
                "total": len(markets_all),
                "mapped": mapped_count,
                "unmapped": unmapped_count,
                "actualPriceBacked": actual_count,
                "directoryOnly": directory_only_count,
            },
            "metadata": meta,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_unified_mandi_directory: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_market_detail(
    market_id: str,
    crop: Optional[str] = None,
    db=None,
) -> Optional[dict[str, Any]]:
    """Return full details for a single mandi by id, marketId, or normalized market name."""
    probe = clean_text(market_id)
    if not probe:
        raise ValueError("Market ID is required.")
    probe_lower = probe.lower()
    probe_norm = normalize_mandi_key(probe)

    directory = get_unified_mandi_directory(include_unmapped=True, db=db)
    matched = None
    for m in directory["markets"]:
        if (
            str(m.get("id") or "").lower() == probe_lower
            or str(m.get("marketId") or "").lower() == probe_lower
            or normalize_mandi_key(m.get("market")) == probe_norm
        ):
            matched = m
            break

    if not matched:
        return None

    try:
        target_db = db if db is not None else get_db()
        clauses: list[dict[str, Any]] = [
            {"stateKey": normalize_key(matched["state"])},
            {"districtKey": normalize_key(matched["district"])},
            {"marketKey": normalize_key(matched["market"])},
        ]
        if crop:
            crop_q = _build_crop_query(crop)
            if crop_q:
                clauses.append(crop_q)
        docs = list(
            target_db[COLLECTION_NAME]
            .find({"$and": clauses})
            .sort([("arrivalDate", DESCENDING), ("commodityNormalized", ASCENDING)])
        )
        prices = [_serialize_mandi_doc(d) for d in docs]
        return {
            "market": matched,
            "prices": prices,
            "priceCount": len(prices),
            "metadata": directory["metadata"],
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_market_detail: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_mandi_price_history(
    crop: str,
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    variety: Optional[str] = None,
    grade: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    db=None,
) -> dict[str, Any]:
    """Return ONLY actual historical price series from MongoDB (never manufactures history)."""
    if not clean_text(crop):
        raise ValueError("Query parameter 'crop' (or 'commodity'/'cropId') is required.")

    clauses: list[dict[str, Any]] = [_build_crop_query(crop)]
    for field_key, raw_val in (
        ("stateKey", state),
        ("districtKey", district),
        ("marketKey", market),
        ("varietyKey", variety),
        ("gradeKey", grade),
    ):
        f = _build_text_filter(field_key, raw_val)
        if f:
            clauses.append(f)

    date_range: dict[str, str] = {}
    if date_from:
        parsed_from = parse_arrival_date(date_from)
        if not parsed_from:
            raise ValueError(f"Invalid dateFrom format '{date_from}'. Use YYYY-MM-DD or DD/MM/YYYY.")
        date_range["$gte"] = parsed_from[0]
    if date_to:
        parsed_to = parse_arrival_date(date_to)
        if not parsed_to:
            raise ValueError(f"Invalid dateTo format '{date_to}'. Use YYYY-MM-DD or DD/MM/YYYY.")
        date_range["$lte"] = parsed_to[0]
    if date_range:
        clauses.append({"arrivalDate": date_range})

    try:
        target_db = db if db is not None else get_db()
        docs = list(
            target_db[COLLECTION_NAME]
            .find({"$and": clauses})
            .sort([("arrivalDate", ASCENDING), ("market", ASCENDING)])
        )
        meta = get_mandi_dataset_metadata(db=target_db)

        by_date: dict[str, dict[str, Any]] = {}
        for d in docs:
            ad = d.get("arrivalDate")
            if not ad:
                continue
            bucket = by_date.setdefault(ad, {"modals": [], "mins": [], "maxs": [], "count": 0, "markets": set()})
            bucket["count"] += 1
            if d.get("market"):
                bucket["markets"].add(d["market"])
            if isinstance(d.get("modalPrice"), (int, float)) and d["modalPrice"] > 0:
                bucket["modals"].append(float(d["modalPrice"]))
            if isinstance(d.get("minPrice"), (int, float)) and d["minPrice"] > 0:
                bucket["mins"].append(float(d["minPrice"]))
            if isinstance(d.get("maxPrice"), (int, float)) and d["maxPrice"] > 0:
                bucket["maxs"].append(float(d["maxPrice"]))

        series: list[dict[str, Any]] = []
        for ad in sorted(by_date.keys()):
            b = by_date[ad]
            if not b["modals"] and not b["mins"] and not b["maxs"]:
                continue
            avg_modal = round(sum(b["modals"]) / len(b["modals"]), 2) if b["modals"] else None
            series.append({
                "date": ad,
                "day": format_date_display(ad),
                "price": avg_modal if avg_modal is not None else (min(b["mins"]) if b["mins"] else max(b["maxs"])),
                "modalPrice": avg_modal,
                "minPrice": min(b["mins"]) if b["mins"] else None,
                "maxPrice": max(b["maxs"]) if b["maxs"] else None,
                "recordCount": b["count"],
                "marketCount": len(b["markets"]),
                "type": "agmarknet_actual",
            })

        distinct_dates = len(series)
        has_history = distinct_dates >= 2
        if distinct_dates == 0:
            msg = "No actual AGMARKNET historical price records matched these filters."
        elif distinct_dates == 1:
            msg = (
                f"Only a single arrival date ({series[0]['day']}) exists in the imported dataset. "
                "More arrival dates are required to display a historical trend chart."
            )
        else:
            msg = f"Showing {distinct_dates} actual arrival dates from AGMARKNET records."

        return {
            "crop": clean_text(crop),
            "series": series,
            "distinctDates": distinct_dates,
            "hasHistory": has_history,
            "totalRecords": len(docs),
            "priceUnit": PRICE_UNIT,
            "dataSource": meta["dataSource"],
            "dataSourceLabel": meta["dataSourceLabel"],
            "isActualData": True,
            "message": msg,
            "metadata": meta,
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_mandi_price_history: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc


def get_dashboard_summary(db=None) -> dict[str, Any]:
    """Return real MongoDB counts and mandi dataset stats, honestly flagging unavailable live stats."""
    try:
        target_db = db if db is not None else get_db()
        mandi_summary = get_mandi_summary(db=target_db)
        directory = get_unified_mandi_directory(include_unmapped=True, db=target_db)
        reference_crops = target_db["crops"].count_documents({"recordType": "reference"})
        submissions = target_db["crops"].count_documents({"recordType": "submission"})
        comparisons = target_db["comparison_history"].count_documents({})
        recommendations = target_db["recommendations"].count_documents({})
        simulations = target_db["simulations"].count_documents({})
        chat_messages = target_db["chat_history"].count_documents({})
        interview_sessions = target_db["crop_interview_sessions"].count_documents({})

        return {
            "mandiSummary": mandi_summary,
            "directoryCounts": directory["counts"],
            "databaseCounts": {
                "referenceCrops": int(reference_crops),
                "mandiCommodities": int(mandi_summary.get("totalCommodities", 0)),
                "farmerSubmissions": int(submissions),
                "savedComparisons": int(comparisons),
                "savedRecommendations": int(recommendations),
                "savedSimulations": int(simulations),
                "chatMessages": int(chat_messages),
                "interviewSessions": int(interview_sessions),
            },
            "unavailableStats": {
                "liveArrivals": None,
                "liveIntradayTicker": None,
                "weatherForecast": None,
            },
            "unavailableReason": (
                "Live intraday arrivals, real-time ticker feeds, and weather forecasts are not connected. "
                "Mandi counts reflect the imported AGMARKNET CSV dataset."
            ),
        }
    except PyMongoError as exc:
        logger.error("MongoDB error in get_dashboard_summary: %s", type(exc).__name__)
        raise DatabaseConnectionError() from exc
