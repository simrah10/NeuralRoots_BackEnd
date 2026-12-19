"""MongoDB Atlas connection pool, collection indexes, and seed data management."""

import logging
import re
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from config import Config

logger = logging.getLogger(__name__)


class DatabaseConnectionError(Exception):
    """Raised when MongoDB Atlas is unreachable or misconfigured (never leaks URI)."""

    def __init__(self, message: str = "Database service is temporarily unavailable."):
        super().__init__(message)
        self.message = message


SEED_CROPS = [
    {
        "id": "wheat",
        "name": "Wheat",
        "category": "Grain",
        "defaultUnit": "quintals",
        "referencePricePerQuintal": 2425,
        "typicalRange": [2280, 2620],
        "shelfLifeDays": {"proper": 90, "basic": 40, "none": 12},
        "dailySpoilageRate": {"proper": 0.0005, "basic": 0.0018, "none": 0.006},
        "storageCostPerQuintalPerDay": {"proper": 1.8, "basic": 0.8, "none": 0.0},
        "trendDirection": "rising",
        "trend7DayPct": 2.6,
        "waitGainPerDayPct": 0.35,
        "peakWaitDay": 14,
        "priceHistory": [
            {"day": "Day -14", "price": 2340, "type": "sample"},
            {"day": "Day -10", "price": 2365, "type": "sample"},
            {"day": "Day -7", "price": 2380, "type": "sample"},
            {"day": "Day -3", "price": 2405, "type": "sample"},
            {"day": "Today", "price": 2425, "type": "sample"},
            {"day": "+3 Days", "price": 2450, "type": "estimate"},
            {"day": "+7 Days", "price": 2485, "type": "estimate"},
            {"day": "+14 Days", "price": 2530, "type": "estimate"},
        ],
        "tip": "Clean, dry wheat with under 12% moisture usually attracts Grade A buyers and lower deductions.",
        "isCustom": False,
    },
    {
        "id": "rice",
        "name": "Rice (Paddy)",
        "category": "Grain",
        "defaultUnit": "quintals",
        "referencePricePerQuintal": 2320,
        "typicalRange": [2150, 2550],
        "shelfLifeDays": {"proper": 100, "basic": 45, "none": 14},
        "dailySpoilageRate": {"proper": 0.0006, "basic": 0.002, "none": 0.0055},
        "storageCostPerQuintalPerDay": {"proper": 2.0, "basic": 0.9, "none": 0.0},
        "trendDirection": "steady",
        "trend7DayPct": 1.1,
        "waitGainPerDayPct": 0.14,
        "peakWaitDay": 12,
        "priceHistory": [
            {"day": "Day -14", "price": 2290, "type": "sample"},
            {"day": "Day -10", "price": 2295, "type": "sample"},
            {"day": "Day -7", "price": 2305, "type": "sample"},
            {"day": "Day -3", "price": 2315, "type": "sample"},
            {"day": "Today", "price": 2320, "type": "sample"},
            {"day": "+3 Days", "price": 2330, "type": "estimate"},
            {"day": "+7 Days", "price": 2345, "type": "estimate"},
            {"day": "+14 Days", "price": 2365, "type": "estimate"},
        ],
        "tip": "When paddy prices are steady, selling sooner often avoids unnecessary storage fees.",
        "isCustom": False,
    },
    {
        "id": "tomato",
        "name": "Tomato",
        "category": "Vegetable",
        "defaultUnit": "kg",
        "referencePricePerQuintal": 2100,
        "typicalRange": [1500, 2800],
        "shelfLifeDays": {"proper": 12, "basic": 5, "none": 2},
        "dailySpoilageRate": {"proper": 0.018, "basic": 0.045, "none": 0.095},
        "storageCostPerQuintalPerDay": {"proper": 12.0, "basic": 3.5, "none": 0.0},
        "trendDirection": "volatile",
        "trend7DayPct": -3.2,
        "waitGainPerDayPct": -0.25,
        "peakWaitDay": 2,
        "priceHistory": [
            {"day": "Day -14", "price": 2280, "type": "sample"},
            {"day": "Day -10", "price": 2360, "type": "sample"},
            {"day": "Day -7", "price": 2190, "type": "sample"},
            {"day": "Day -3", "price": 2140, "type": "sample"},
            {"day": "Today", "price": 2100, "type": "sample"},
            {"day": "+3 Days", "price": 2050, "type": "estimate"},
            {"day": "+7 Days", "price": 2020, "type": "estimate"},
            {"day": "+14 Days", "price": 1980, "type": "estimate"},
        ],
        "tip": "Tomatoes spoil rapidly. Selling quickly at the best nearby market protects your net profit.",
        "isCustom": False,
    },
    {
        "id": "onion",
        "name": "Onion",
        "category": "Vegetable",
        "defaultUnit": "quintals",
        "referencePricePerQuintal": 2680,
        "typicalRange": [2300, 3200],
        "shelfLifeDays": {"proper": 60, "basic": 25, "none": 8},
        "dailySpoilageRate": {"proper": 0.0025, "basic": 0.007, "none": 0.022},
        "storageCostPerQuintalPerDay": {"proper": 3.2, "basic": 1.4, "none": 0.0},
        "trendDirection": "rising",
        "trend7DayPct": 5.4,
        "waitGainPerDayPct": 0.58,
        "peakWaitDay": 10,
        "priceHistory": [
            {"day": "Day -14", "price": 2440, "type": "sample"},
            {"day": "Day -10", "price": 2500, "type": "sample"},
            {"day": "Day -7", "price": 2545, "type": "sample"},
            {"day": "Day -3", "price": 2620, "type": "sample"},
            {"day": "Today", "price": 2680, "type": "sample"},
            {"day": "+3 Days", "price": 2740, "type": "estimate"},
            {"day": "+7 Days", "price": 2810, "type": "estimate"},
            {"day": "+14 Days", "price": 2875, "type": "estimate"},
        ],
        "tip": "Well-cured, ventilated onions hold weight better and can capture rising seasonal prices.",
        "isCustom": False,
    },
    {
        "id": "potato",
        "name": "Potato",
        "category": "Vegetable",
        "defaultUnit": "quintals",
        "referencePricePerQuintal": 1740,
        "typicalRange": [1520, 1980],
        "shelfLifeDays": {"proper": 75, "basic": 28, "none": 10},
        "dailySpoilageRate": {"proper": 0.0014, "basic": 0.004, "none": 0.015},
        "storageCostPerQuintalPerDay": {"proper": 3.0, "basic": 1.2, "none": 0.0},
        "trendDirection": "rising",
        "trend7DayPct": 3.1,
        "waitGainPerDayPct": 0.32,
        "peakWaitDay": 10,
        "priceHistory": [
            {"day": "Day -14", "price": 1660, "type": "sample"},
            {"day": "Day -10", "price": 1680, "type": "sample"},
            {"day": "Day -7", "price": 1695, "type": "sample"},
            {"day": "Day -3", "price": 1720, "type": "sample"},
            {"day": "Today", "price": 1740, "type": "sample"},
            {"day": "+3 Days", "price": 1765, "type": "estimate"},
            {"day": "+7 Days", "price": 1790, "type": "estimate"},
            {"day": "+14 Days", "price": 1820, "type": "estimate"},
        ],
        "tip": "Sort out bruised tubers before cold storage so rot does not spread across good sacks.",
        "isCustom": False,
    },
    {
        "id": "soybean",
        "name": "Soybean",
        "category": "Oilseed",
        "defaultUnit": "quintals",
        "referencePricePerQuintal": 4580,
        "typicalRange": [4320, 4880],
        "shelfLifeDays": {"proper": 90, "basic": 35, "none": 14},
        "dailySpoilageRate": {"proper": 0.0007, "basic": 0.0022, "none": 0.007},
        "storageCostPerQuintalPerDay": {"proper": 2.2, "basic": 1.0, "none": 0.0},
        "trendDirection": "rising",
        "trend7DayPct": 3.8,
        "waitGainPerDayPct": 0.42,
        "peakWaitDay": 14,
        "priceHistory": [
            {"day": "Day -14", "price": 4380, "type": "sample"},
            {"day": "Day -10", "price": 4410, "type": "sample"},
            {"day": "Day -7", "price": 4445, "type": "sample"},
            {"day": "Day -3", "price": 4520, "type": "sample"},
            {"day": "Today", "price": 4580, "type": "sample"},
            {"day": "+3 Days", "price": 4635, "type": "estimate"},
            {"day": "+7 Days", "price": 4705, "type": "estimate"},
            {"day": "+14 Days", "price": 4780, "type": "estimate"},
        ],
        "tip": "Higher oil-content Grade A soybean often receives strong demand from processor mandis.",
        "isCustom": False,
    },
]

SEED_MARKETS = [
    {
        "id": "local-mandi",
        "name": "Local Block Mandi",
        "location": "Nearby Town Center",
        "type": "Local Mandi",
        "distanceKm": 12,
        "transportPerKmPerQuintal": 2.1,
        "transportBaseFee": 280,
        "loadingPerQuintal": 32,
        "marketFeeRate": 0.015,
        "demandLevel": "Moderate",
        "paymentSpeed": "Same day",
        "priceFactorByCrop": {
            "wheat": 0.96, "rice": 0.97, "tomato": 0.99,
            "onion": 0.95, "potato": 0.97, "soybean": 0.96,
        },
        "highlights": ["Shortest travel distance", "Fast same-day payment"],
        "dataSource": "sample",
    },
    {
        "id": "greenfield-apmc",
        "name": "Greenfield Regional APMC",
        "location": "District Market Yard",
        "type": "Regional APMC",
        "distanceKm": 34,
        "transportPerKmPerQuintal": 1.85,
        "transportBaseFee": 460,
        "loadingPerQuintal": 38,
        "marketFeeRate": 0.02,
        "demandLevel": "High",
        "paymentSpeed": "Within 24 hours",
        "priceFactorByCrop": {
            "wheat": 1.055, "rice": 1.035, "tomato": 1.07,
            "onion": 1.065, "potato": 1.045, "soybean": 1.05,
        },
        "highlights": ["Strong wholesale buyer competition", "Digital weighing available"],
        "dataSource": "sample",
    },
    {
        "id": "valley-hub",
        "name": "Valley Agro Hub",
        "location": "Highway Corridor Yard",
        "type": "Wholesale Hub",
        "distanceKm": 56,
        "transportPerKmPerQuintal": 1.7,
        "transportBaseFee": 640,
        "loadingPerQuintal": 40,
        "marketFeeRate": 0.018,
        "demandLevel": "High",
        "paymentSpeed": "1–2 days",
        "priceFactorByCrop": {
            "wheat": 1.08, "rice": 1.05, "tomato": 1.09,
            "onion": 1.095, "potato": 1.08, "soybean": 1.075,
        },
        "highlights": ["Highest sample headline price", "Direct retail chain buyers"],
        "dataSource": "sample",
    },
    {
        "id": "krishi-cooperative",
        "name": "Krishi Vikas Co-op Yard",
        "location": "East Taluka Junction",
        "type": "Cooperative",
        "distanceKm": 22,
        "transportPerKmPerQuintal": 1.95,
        "transportBaseFee": 340,
        "loadingPerQuintal": 26,
        "marketFeeRate": 0.01,
        "demandLevel": "Good",
        "paymentSpeed": "Within 24 hours",
        "priceFactorByCrop": {
            "wheat": 1.015, "rice": 1.01, "tomato": 1.02,
            "onion": 1.01, "potato": 1.015, "soybean": 1.02,
        },
        "highlights": ["Lowest market fee (1%)", "Reduced loading charges"],
        "dataSource": "sample",
    },
    {
        "id": "metro-terminal",
        "name": "Metro Terminal Market",
        "location": "City Outer Ring Road",
        "type": "Terminal Market",
        "distanceKm": 88,
        "transportPerKmPerQuintal": 1.55,
        "transportBaseFee": 980,
        "loadingPerQuintal": 46,
        "marketFeeRate": 0.025,
        "demandLevel": "Very High",
        "paymentSpeed": "2–3 days",
        "priceFactorByCrop": {
            "wheat": 1.095, "rice": 1.06, "tomato": 1.11,
            "onion": 1.105, "potato": 1.09, "soybean": 1.085,
        },
        "highlights": ["Large bulk buyer volume", "Longer transport increases total cost"],
        "dataSource": "sample",
    },
]

_client_lock = threading.Lock()
_mongo_client: Optional[MongoClient] = None
_override_db: Optional[Database] = None
_connection_logged = False
_URI_CREDENTIAL_PATTERN = re.compile(r"mongodb(?:\+srv)?://[^\s'\",]+", re.IGNORECASE)


def _sanitize_error_detail(exc: Exception) -> str:
    """Return error type and sanitized message with any MongoDB URI/credentials redacted."""
    msg = _URI_CREDENTIAL_PATTERN.sub("mongodb://***", str(exc))
    if Config.MONGODB_URI:
        msg = msg.replace(Config.MONGODB_URI, "mongodb://***")
    # Truncate overly verbose PyMongo topology dumps
    msg = msg.splitlines()[0][:240] if msg else ""
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _log_connection_success(db_name: str) -> None:
    """Log MongoDB Atlas connection confirmation once per process/reset."""
    global _connection_logged
    with _client_lock:
        if _connection_logged:
            return
        _connection_logged = True
    logger.info(
        "MongoDB Atlas connection successful | Database: %s | Provider: mongodb_atlas",
        db_name,
    )


def set_db_override(db: Optional[Database]) -> None:
    """Inject a database instance (e.g. mongomock in tests) and reset connection log flag."""
    global _override_db, _connection_logged
    _override_db = db
    with _client_lock:
        _connection_logged = False


def reset_client() -> None:
    """Close and clear the cached MongoClient."""
    global _mongo_client, _connection_logged
    with _client_lock:
        if _mongo_client is not None:
            _mongo_client.close()
            _mongo_client = None
        _connection_logged = False


def get_client() -> MongoClient:
    """Return a singleton pooled MongoClient."""
    global _mongo_client
    if _mongo_client is not None:
        return _mongo_client

    with _client_lock:
        if _mongo_client is not None:
            return _mongo_client

        uri = Config.MONGODB_URI
        if not uri:
            logger.error("MongoDB Atlas connection failed | MONGODB_URI is not configured")
            raise DatabaseConnectionError(
                "MONGODB_URI is not configured. Please set it in backend/.env."
            )

        try:
            _mongo_client = MongoClient(
                uri,
                maxPoolSize=Config.MONGODB_MAX_POOL_SIZE,
                serverSelectionTimeoutMS=Config.MONGODB_SERVER_SELECTION_TIMEOUT_MS,
            )
            return _mongo_client
        except Exception as exc:
            logger.error(
                "MongoDB Atlas connection failed | Database: %s | Error: %s",
                Config.MONGODB_DATABASE,
                _sanitize_error_detail(exc),
            )
            raise DatabaseConnectionError() from exc


def get_db(db_name: Optional[str] = None) -> Database:
    """Return the active MongoDB database handle (reusing pooled client)."""
    if _override_db is not None:
        return _override_db
    client = get_client()
    return client[db_name or Config.MONGODB_DATABASE]


def ping_db() -> bool:
    """Check whether MongoDB Atlas is reachable."""
    try:
        db = get_db()
        db.command("ping")
        _log_connection_success(db.name)
        return True
    except DatabaseConnectionError:
        return False
    except Exception as exc:
        logger.error(
            "MongoDB Atlas ping failed | Database: %s | Error: %s",
            Config.MONGODB_DATABASE,
            _sanitize_error_detail(exc),
        )
        return False


def parse_object_id(raw_id: str) -> Optional[ObjectId]:
    """Safely parse a string into a BSON ObjectId, returning None if invalid."""
    try:
        return ObjectId(str(raw_id))
    except (InvalidId, TypeError, ValueError):
        return None


def serialize_doc(doc: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Convert MongoDB ObjectIds and datetimes in a document into JSON-safe values."""
    if doc is None:
        return None
    out: dict[str, Any] = {}
    for k, v in doc.items():
        if k == "_id":
            out["_id"] = str(v)
        elif isinstance(v, ObjectId):
            out[k] = str(v)
        elif isinstance(v, datetime):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def ensure_mandi_indexes(target_db: Database) -> None:
    """Create idempotent unique and query indexes on the 'mandi_prices' collection."""
    mandi_col = target_db["mandi_prices"]
    # Prevent duplicate records across repeated imports of the same AGMARKNET data
    mandi_col.create_index(
        [
            ("stateKey", ASCENDING),
            ("districtKey", ASCENDING),
            ("marketKey", ASCENDING),
            ("commodityKey", ASCENDING),
            ("varietyKey", ASCENDING),
            ("gradeKey", ASCENDING),
            ("arrivalDate", ASCENDING),
        ],
        unique=True,
        name="uniq_mandi_price_record",
    )
    mandi_col.create_index(
        [("cropId", ASCENDING), ("stateKey", ASCENDING), ("districtKey", ASCENDING), ("arrivalDate", DESCENDING)],
        name="idx_mandi_crop_location_date",
    )
    mandi_col.create_index(
        [("commodityKey", ASCENDING), ("arrivalDate", DESCENDING)],
        name="idx_mandi_commodity_date",
    )
    mandi_col.create_index(
        [("commodityKey", ASCENDING), ("marketKey", ASCENDING), ("arrivalDate", DESCENDING)],
        name="idx_mandi_commodity_market_date",
    )
    mandi_col.create_index(
        [("stateKey", ASCENDING), ("districtKey", ASCENDING), ("marketKey", ASCENDING)],
        name="idx_mandi_state_district_market",
    )
    mandi_col.create_index(
        [("arrivalDate", DESCENDING), ("importedAt", DESCENDING)],
        name="idx_mandi_arrival_date_desc",
    )


def init_db(db: Optional[Database] = None) -> None:
    """Verify connection via ping, create indexes across all collections, and seed defaults."""
    try:
        target_db = db if db is not None else get_db()
        target_db.command("ping")
        _log_connection_success(target_db.name)

        # Indexes for all collections (7 existing + mandi_prices)
        target_db["farmers"].create_index([("createdAt", DESCENDING)])

        # Crops stores both reference crop metadata (with id) and farmer crop submissions
        target_db["crops"].create_index([("id", ASCENDING)], unique=True, sparse=True)
        target_db["crops"].create_index([("recordType", ASCENDING), ("createdAt", DESCENDING)])

        target_db["markets"].create_index([("id", ASCENDING)], unique=True)
        target_db["markets"].create_index([("type", ASCENDING)])

        target_db["recommendations"].create_index([("createdAt", DESCENDING)])
        target_db["recommendations"].create_index([("cropId", ASCENDING)])

        target_db["simulations"].create_index([("createdAt", DESCENDING)])
        target_db["chat_history"].create_index([("createdAt", DESCENDING)])
        target_db["comparison_history"].create_index([("createdAt", DESCENDING)])

        ensure_mandi_indexes(target_db)

        target_db["crop_interview_sessions"].create_index([("sessionId", ASCENDING)], unique=True)
        target_db["crop_interview_sessions"].create_index([("updatedAt", DESCENDING)])
        target_db["crop_interview_sessions"].create_index([("status", ASCENDING), ("updatedAt", DESCENDING)])

        _seed_crops(target_db)
        _seed_markets(target_db)
    except PyMongoError as exc:
        logger.error(
            "MongoDB Atlas initialization failed | Database: %s | Error: %s",
            Config.MONGODB_DATABASE,
            _sanitize_error_detail(exc),
        )
        raise DatabaseConnectionError("Could not initialize MongoDB collections.") from exc


def _seed_crops(db: Database) -> None:
    now = datetime.now(timezone.utc)
    for crop in SEED_CROPS:
        db["crops"].update_one(
            {"id": crop["id"], "recordType": "reference"},
            {"$setOnInsert": {**crop, "recordType": "reference", "createdAt": now}},
            upsert=True,
        )


def _seed_markets(db: Database) -> None:
    for market in SEED_MARKETS:
        db["markets"].update_one(
            {"id": market["id"]},
            {"$setOnInsert": market},
            upsert=True,
        )
