"""Centralized Market Price & Deterministic Demo Fallback Service.

Implements strict price source priority across the entire NeuralRoots backend:
1. Actual AGMARKNET / imported mandi price records (``mandi_prices``).
2. Actual MongoDB market/crop reference records (when explicitly marked actual).
3. Deterministic, crop-aware DEMO fallback price (INR per quintal).

Guarantees:
- Never replaces a valid real market price with a mock price.
- Never inserts generated mock prices into real MongoDB collections.
- Never returns negative, zero, NaN, or invalid prices.
- Produces deterministic values for the same (crop, variety, state, district, mandi) tuple.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from database.db import DatabaseConnectionError, get_db
from services.mandi_directory import (
    HUB_TIER_FACTOR,
    PUBLISHED_MANDI_COORDINATES,
    _fnv1a_32,
    normalize_mandi_key,
)
from services.mandi_import_service import clean_text, normalize_key
from utils.formatters import js_round, js_to_fixed

logger = logging.getLogger(__name__)

PRICE_UNIT = "INR/quintal"
DEMO_TOOLTIP_TEXT = "Illustrative demo estimate, not a verified live mandi price."
_IST = timezone(timedelta(hours=5, minutes=30))

TRANSPORT_RATE_PER_KM = 20.0
TRANSPORT_ROAD_FACTOR = 1.25
TRANSPORT_MIN_LOCAL_KM = 8
TRANSPORT_MIN_FALLBACK_KM = 12
TRANSPORT_MAX_FALLBACK_KM = 140

# Canonical Indian agricultural price baselines (INR per quintal) — aligned 1:1 with
# backend/database/db.py SEED_CROPS, frontend src/data/cropsData.js, and src/services/marketPriceService.js
CROP_PRICE_BASELINES: dict[str, dict[str, Any]] = {
    "wheat": {"name": "Wheat", "variety": "Lokwan", "ref": 2425, "range": (2280, 2620)},
    "rice": {"name": "Rice (Paddy)", "variety": "Sona Masuri", "ref": 2320, "range": (2150, 2550)},
    "paddy": {"name": "Rice (Paddy)", "variety": "BPT 5204", "ref": 2320, "range": (2150, 2550)},
    "tomato": {"name": "Tomato", "variety": "Hybrid", "ref": 2100, "range": (1500, 2800)},
    "onion": {"name": "Onion", "variety": "Red", "ref": 2680, "range": (2300, 3200)},
    "potato": {"name": "Potato", "variety": "Jyoti", "ref": 1740, "range": (1520, 1980)},
    "soybean": {"name": "Soybean", "variety": "JS-335", "ref": 4580, "range": (4320, 4880)},
    "cotton": {"name": "Cotton", "variety": "Long Staple", "ref": 7800, "range": (6800, 9600)},
    "groundnut": {"name": "Groundnut", "variety": "Kadiri-6", "ref": 6500, "range": (5800, 7600)},
    "maize": {"name": "Maize", "variety": "Hybrid", "ref": 2250, "range": (1950, 2550)},
    "chilli": {"name": "Chilli", "variety": "Teja", "ref": 14200, "range": (11500, 17500)},
    "red-chilli": {"name": "Red Chilli", "variety": "Guntur Teja", "ref": 14200, "range": (11500, 17500)},
    "gram": {"name": "Bengal Gram (Chana)", "variety": "Desi", "ref": 5900, "range": (5200, 6800)},
    "bengal-gram": {"name": "Bengal Gram (Chana)", "variety": "Desi", "ref": 5900, "range": (5200, 6800)},
    "chana": {"name": "Bengal Gram (Chana)", "variety": "Desi", "ref": 5900, "range": (5200, 6800)},
    "tur": {"name": "Tur (Arhar)", "variety": "Red Gram", "ref": 8400, "range": (7200, 9800)},
    "arhar": {"name": "Tur (Arhar)", "variety": "Red Gram", "ref": 8400, "range": (7200, 9800)},
    "red-gram": {"name": "Red Gram", "variety": "LRG-41", "ref": 8400, "range": (7200, 9800)},
    "moong": {"name": "Moong (Green Gram)", "variety": "Green Gram", "ref": 7900, "range": (7000, 8900)},
    "urad": {"name": "Urad (Black Gram)", "variety": "Black Gram", "ref": 7600, "range": (6800, 8600)},
    "sugarcane": {"name": "Sugarcane", "variety": "Co 86032", "ref": 340, "range": (310, 390)},
    "turmeric": {"name": "Turmeric", "variety": "Nizamabad Bulb", "ref": 11800, "range": (9500, 14500)},
    "banana": {"name": "Banana", "variety": "Grand Naine", "ref": 1750, "range": (1200, 2400)},
    "mango": {"name": "Mango", "variety": "Banganapalli", "ref": 4500, "range": (3200, 6500)},
    "mustard": {"name": "Mustard", "variety": "Yellow", "ref": 5650, "range": (5100, 6400)},
    "jowar": {"name": "Jowar (Sorghum)", "variety": "White", "ref": 3150, "range": (2750, 3650)},
    "bajra": {"name": "Bajra (Pearl Millet)", "variety": "Hybrid", "ref": 2550, "range": (2250, 2950)},
}

GENERIC_DEMO_BASELINE = {"name": "Generic Agricultural Commodity", "variety": "Standard", "ref": 2450, "range": (2100, 2900)}


def _ist_today_pair() -> tuple[str, str]:
    now_ist = datetime.now(_IST).date()
    return now_ist.isoformat(), now_ist.strftime("%d %b %Y")


def _lookup_baseline_meta(crop: Optional[str]) -> Optional[dict[str, Any]]:
    cid = normalize_key(str(crop or "")).replace(" ", "-")
    baseline = CROP_PRICE_BASELINES.get(cid)
    if not baseline and cid:
        for k, v in CROP_PRICE_BASELINES.items():
            if k in cid or cid in k:
                baseline = v
                break
    return baseline


def generate_deterministic_price_history(
    crop: Optional[str],
    modal_price: float,
    min_bound: float,
    max_bound: float,
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Build a deterministic 14-day historical + near-term trend series bounded in crop range."""
    safe_modal = max(100.0, float(modal_price))
    low_b = max(50.0, min(float(min_bound), safe_modal * 0.88))
    high_b = max(safe_modal * 1.12, float(max_bound))
    seed_base = f"hist||{normalize_mandi_key(state or '')}||{normalize_mandi_key(district or '')}||{normalize_mandi_key(market or '')}||{normalize_mandi_key(crop or 'generic')}"
    today_ist = datetime.now(_IST).date()

    offsets = [
        (-14, "Day -14", "sample"),
        (-10, "Day -10", "sample"),
        (-7, "Day -7", "sample"),
        (-3, "Day -3", "sample"),
        (0, "Today", "sample"),
        (3, "+3 Days", "estimate"),
        (7, "+7 Days", "estimate"),
        (14, "+14 Days", "estimate"),
    ]
    series: list[dict[str, Any]] = []
    for day_offset, label, pt_type in offsets:
        if day_offset == 0:
            price = int(round(safe_modal / 10.0) * 10)
        else:
            h = _fnv1a_32(f"{seed_base}||{day_offset}")
            wave = ((h % 101) - 50) / 1000.0  # -5% to +5%
            raw = safe_modal * (1.0 + wave)
            price = int(round(raw / 10.0) * 10)
            price = int(min(high_b, max(low_b, price)))
        price = max(100, price)
        series.append({
            "day": label,
            "date": (today_ist + timedelta(days=day_offset)).isoformat(),
            "price": price,
            "modalPrice": price,
            "type": pt_type,
            "dataSourceClassification": "DEMO",
        })
    return series


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_positive_float(val: Any) -> Optional[float]:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _resolve_crop_baseline(
    crop: Optional[str],
    reference_price: Optional[float] = None,
    typical_range: Optional[list[float] | tuple[float, float]] = None,
) -> tuple[float, float, float, bool]:
    """Return (ref_price, min_price, max_price, is_generic_estimate).

    Canonical CROP_PRICE_BASELINES entries take precedence over caller-supplied
    reference_price so stale duplicated metadata cannot drift across views.
    Custom/unknown crops still honor explicit reference_price when provided.
    """
    baseline = _lookup_baseline_meta(crop)
    if baseline:
        return float(baseline["ref"]), float(baseline["range"][0]), float(baseline["range"][1]), False

    safe_ref = _safe_positive_float(reference_price)
    if safe_ref is not None:
        if (
            typical_range
            and len(typical_range) == 2
            and _safe_positive_float(typical_range[0]) is not None
            and _safe_positive_float(typical_range[1]) is not None
        ):
            min_p = float(typical_range[0])
            max_p = float(typical_range[1])
        else:
            min_p = round(safe_ref * 0.9, 2)
            max_p = round(safe_ref * 1.12, 2)
        return safe_ref, min_p, max(min_p + 10.0, max_p), False

    return (
        float(GENERIC_DEMO_BASELINE["ref"]),
        float(GENERIC_DEMO_BASELINE["range"][0]),
        float(GENERIC_DEMO_BASELINE["range"][1]),
        True,
    )


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    earth_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return js_to_fixed(2.0 * earth_km * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a))), 1)


def _find_origin_coords(farmer_location: str) -> Optional[tuple[float, float]]:
    loc_key = normalize_mandi_key(farmer_location)
    if not loc_key:
        return None
    for entry in PUBLISHED_MANDI_COORDINATES:
        m_short = normalize_mandi_key(
            entry["market"].replace("APMC", "").replace("apmc", "").replace("Market Yard", "").replace("market yard", "")
        )
        if m_short and len(m_short) >= 4 and m_short in loc_key:
            return float(entry["latitude"]), float(entry["longitude"])
    for entry in PUBLISHED_MANDI_COORDINATES:
        dt_key = normalize_mandi_key(entry["district"])
        if dt_key and len(dt_key) >= 4 and dt_key in loc_key:
            return float(entry["latitude"]), float(entry["longitude"])
    return None


def _find_dest_coords(market: dict[str, Any]) -> Optional[tuple[float, float]]:
    lat = market.get("latitude")
    lng = market.get("longitude")
    try:
        if lat is not None and lng is not None:
            flat, flng = float(lat), float(lng)
            if math.isfinite(flat) and math.isfinite(flng) and -90.0 <= flat <= 90.0 and -180.0 <= flng <= 180.0:
                return flat, flng
    except (TypeError, ValueError):
        pass
    mk = normalize_mandi_key(market.get("market") or market.get("name") or "")
    if not mk:
        return None
    st = normalize_mandi_key(market.get("state") or "")
    dt = normalize_mandi_key(market.get("district") or "")
    for entry in PUBLISHED_MANDI_COORDINATES:
        if normalize_mandi_key(entry["market"]) != mk:
            continue
        if st and normalize_mandi_key(entry["state"]) != st:
            continue
        if dt and normalize_mandi_key(entry["district"]) != dt:
            continue
        return float(entry["latitude"]), float(entry["longitude"])
    for entry in PUBLISHED_MANDI_COORDINATES:
        if normalize_mandi_key(entry["market"]) == mk:
            return float(entry["latitude"]), float(entry["longitude"])
    return None


def resolve_distance_and_transport(
    market: dict[str, Any],
    farmer_location: str = "",
) -> tuple[int, int]:
    """Resolve consistent (distanceKm, transportCost) mirroring frontend distanceTransport.js 1:1."""
    raw_dist = market.get("distanceKm")
    distance_km: Optional[int] = None
    try:
        if raw_dist is not None and float(raw_dist) > 0 and math.isfinite(float(raw_dist)):
            distance_km = int(round(float(raw_dist)))
    except (TypeError, ValueError):
        pass

    raw_transport = market.get("transportCost")
    existing_transport: Optional[int] = None
    try:
        if raw_transport is not None and float(raw_transport) >= 0 and math.isfinite(float(raw_transport)):
            existing_transport = int(round(float(raw_transport)))
    except (TypeError, ValueError):
        pass

    if distance_km is None:
        origin = _find_origin_coords(farmer_location)
        dest = _find_dest_coords(market)
        if origin and dest:
            straight_km = _haversine_km(origin[0], origin[1], dest[0], dest[1])
            distance_km = max(TRANSPORT_MIN_LOCAL_KM, js_round(straight_km * TRANSPORT_ROAD_FACTOR))
        else:
            loc_key = normalize_mandi_key(farmer_location) or "default"
            st_key = normalize_mandi_key(market.get("state") or "")
            dt_key = normalize_mandi_key(market.get("district") or "")
            mk_key = normalize_mandi_key(market.get("market") or market.get("name") or "") or "mandi"
            span = TRANSPORT_MAX_FALLBACK_KM - TRANSPORT_MIN_FALLBACK_KM + 1
            h = _fnv1a_32(f"{loc_key}||{st_key}||{dt_key}||{mk_key}")
            distance_km = TRANSPORT_MIN_FALLBACK_KM + (h % span)

    transport_cost = (
        existing_transport
        if existing_transport is not None
        else int(round(distance_km * TRANSPORT_RATE_PER_KM))
    )
    return distance_km, transport_cost


def generate_deterministic_demo_price(
    crop: Optional[str] = None,
    variety: Optional[str] = None,
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    reference_price: Optional[float] = None,
    typical_range: Optional[list[float] | tuple[float, float]] = None,
    history_prices: Optional[list[float]] = None,
) -> dict[str, Any]:
    """Generate a deterministic, realistic INR/quintal DEMO price estimate."""
    ref, min_p, max_p, is_generic = _resolve_crop_baseline(
        crop=crop,
        reference_price=reference_price,
        typical_range=typical_range,
    )

    valid_history = [p for p in (history_prices or []) if _safe_positive_float(p) is not None]
    if valid_history:
        hist_avg = sum(float(p) for p in valid_history) / len(valid_history)
        ref = hist_avg
        min_p = min(min_p, round(hist_avg * 0.9, 2))
        max_p = max(max_p, round(hist_avg * 1.12, 2))

    crop_key = normalize_mandi_key(crop or "generic")
    variety_key = normalize_mandi_key(variety or "")
    state_key = normalize_mandi_key(state or "")
    district_key = normalize_mandi_key(district or "")
    market_key = normalize_mandi_key(market or "")

    seed = f"{state_key}||{district_key}||{market_key}||{crop_key}||{variety_key}"
    h = _fnv1a_32(seed)
    # Deterministic spread between -4.5% and +4.5%
    spread = 0.955 + (h % 91) / 1000.0
    tier = HUB_TIER_FACTOR.get(market_key, 1.0)
    # Small variety adjustment (-2% to +2%) when variety is specified
    variety_factor = 1.0
    if variety_key:
        vh = _fnv1a_32(f"var||{variety_key}")
        variety_factor = 0.98 + (vh % 41) / 1000.0

    raw = ref * spread * tier * variety_factor
    rounded = int(round(raw / 10.0) * 10)
    clamped = int(min(max_p, max(min_p, rounded)))
    # Absolute safety floor: never <= 0
    final_price = max(100, clamped)

    # Internally consistent min <= modal <= max spread (deterministic 3%–8% band)
    band_pct_low = 0.03 + ((h >> 4) % 51) / 1000.0
    band_pct_high = 0.03 + ((h >> 9) % 51) / 1000.0
    demo_min = max(100, min(final_price, int(round((final_price * (1.0 - band_pct_low)) / 10.0) * 10)))
    demo_max = max(final_price, int(round((final_price * (1.0 + band_pct_high)) / 10.0) * 10))
    available_qty = int(80 + ((h >> 6) % 871))  # 80..950 quintals
    arrival_iso, arrival_display = _ist_today_pair()

    baseline_meta = _lookup_baseline_meta(crop)
    resolved_variety = clean_text(variety) or (baseline_meta["variety"] if baseline_meta else GENERIC_DEMO_BASELINE["variety"])
    price_history = generate_deterministic_price_history(
        crop=crop,
        modal_price=final_price,
        min_bound=min_p,
        max_bound=max_p,
        state=state,
        district=district,
        market=market,
    )

    now_iso = _utc_now_iso()
    source_code = "demo_generic_estimate" if is_generic else "demo_crop_estimate"
    source_label = (
        "Generic Demo Estimate (Illustrative)"
        if is_generic
        else "Deterministic Demo Fallback"
    )

    return {
        "crop": clean_text(crop) or "Commodity",
        "cropId": normalize_key(str(crop or "commodity")).replace(" ", "-"),
        "variety": resolved_variety,
        "state": clean_text(state) or None,
        "district": clean_text(district) or None,
        "market": clean_text(market) or None,
        "pricePerQuintal": final_price,
        "minPrice": demo_min,
        "maxPrice": demo_max,
        "modalPrice": final_price,
        "availableQuantityQuintals": available_qty,
        "priceHistory": price_history,
        "priceUnit": PRICE_UNIT,
        "priceType": "DEMO",
        "dataSourceClassification": "DEMO",
        "isActualPrice": False,
        "isDemoFallback": True,
        "isDemoPrice": True,
        "isGenericEstimate": is_generic,
        "priceSource": source_code,
        "source": source_label,
        "arrivalDate": arrival_iso,
        "priceDate": arrival_iso,
        "priceDateDisplay": arrival_display,
        "generatedAt": now_iso,
        "disclaimer": DEMO_TOOLTIP_TEXT,
    }


def _find_actual_mandi_price(
    crop: Optional[str],
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    variety: Optional[str] = None,
    db=None,
) -> Optional[dict[str, Any]]:
    """Tier 1 & 2: Look up actual AGMARKNET/MongoDB price records without raising on empty DB."""
    if not clean_text(crop):
        return None
    try:
        target_db = db if db is not None else get_db()
        col = target_db["mandi_prices"]
    except DatabaseConnectionError:
        return None

    crop_norm = normalize_key(crop)
    crop_slug = crop_norm.replace(" ", "-")
    clauses: list[dict[str, Any]] = [
        {
            "$or": [
                {"cropId": crop_slug},
                {"commodityKey": crop_norm},
                {"commodityNormalizedKey": crop_norm},
            ]
        }
    ]
    for key_field, raw_val in (
        ("stateKey", state),
        ("districtKey", district),
        ("marketKey", market),
        ("varietyKey", variety),
    ):
        cleaned = clean_text(raw_val)
        if cleaned:
            clauses.append({key_field: normalize_key(cleaned)})

    try:
        doc = col.find_one({"$and": clauses}, sort=[("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)])
        if not doc and variety:
            # Relax variety filter if exact variety not found in actual records
            relaxed = [c for c in clauses if "varietyKey" not in c]
            doc = col.find_one({"$and": relaxed}, sort=[("arrivalDate", DESCENDING), ("updatedAt", DESCENDING)])
        if not doc:
            return None

        modal = _safe_positive_float(doc.get("modalPrice"))
        min_p = _safe_positive_float(doc.get("minPrice"))
        max_p = _safe_positive_float(doc.get("maxPrice"))
        resolved = modal or min_p or max_p
        if resolved is None:
            return None

        return {
            "crop": doc.get("commodityNormalized") or doc.get("commodity") or clean_text(crop),
            "cropId": doc.get("cropId") or crop_slug,
            "variety": doc.get("variety") or clean_text(variety) or None,
            "state": doc.get("state") or clean_text(state) or None,
            "district": doc.get("district") or clean_text(district) or None,
            "market": doc.get("market") or clean_text(market) or None,
            "pricePerQuintal": round(resolved, 2),
            "minPrice": min_p,
            "maxPrice": max_p,
            "modalPrice": modal,
            "priceUnit": PRICE_UNIT,
            "priceType": "REAL",
            "dataSourceClassification": "REAL",
            "isActualPrice": True,
            "isDemoFallback": False,
            "isDemoPrice": False,
            "isGenericEstimate": False,
            "priceSource": "agmarknet_mandi",
            "source": doc.get("dataSourceLabel") or "AGMARKNET Mandi Dataset (MongoDB)",
            "priceDate": doc.get("arrivalDate"),
            "priceDateDisplay": doc.get("arrivalDateDisplay") or doc.get("arrivalDate"),
            "generatedAt": _utc_now_iso(),
            "disclaimer": None,
        }
    except PyMongoError as exc:
        logger.warning("MongoDB read error in _find_actual_mandi_price: %s", type(exc).__name__)
        return None


def _find_crop_reference_from_db(crop: Optional[str], db=None) -> tuple[Optional[float], Optional[list[float]], list[float]]:
    """Fetch crop reference price, typical range, and historical prices from MongoDB crops collection if present."""
    if not clean_text(crop):
        return None, None, []
    try:
        target_db = db if db is not None else get_db()
        slug = normalize_key(crop).replace(" ", "-")
        doc = target_db["crops"].find_one({"id": slug, "recordType": "reference"})
        if not doc:
            return None, None, []
        ref = _safe_positive_float(doc.get("referencePricePerQuintal"))
        rng = doc.get("typicalRange") if isinstance(doc.get("typicalRange"), list) else None
        hist = [
            float(pt["price"])
            for pt in (doc.get("priceHistory") or [])
            if isinstance(pt, dict) and _safe_positive_float(pt.get("price")) is not None
        ]
        return ref, rng, hist
    except (DatabaseConnectionError, PyMongoError):
        return None, None, []


def resolve_market_price(
    crop: Optional[str],
    variety: Optional[str] = None,
    state: Optional[str] = None,
    district: Optional[str] = None,
    market: Optional[str] = None,
    reference_price: Optional[float] = None,
    typical_range: Optional[list[float] | tuple[float, float]] = None,
    history_prices: Optional[list[float]] = None,
    include_demo_fallback: bool = True,
    db=None,
) -> Optional[dict[str, Any]]:
    """Resolve market price following strict priority:
    1. Actual AGMARKNET / MongoDB mandi_prices record.
    2. Actual MongoDB reference/history-anchored estimate.
    3. Deterministic crop-specific (or generic) DEMO fallback.
    """
    actual = _find_actual_mandi_price(
        crop=crop,
        state=state,
        district=district,
        market=market,
        variety=variety,
        db=db,
    )
    if actual is not None:
        return actual

    if not include_demo_fallback:
        return None

    db_ref, db_range, db_hist = _find_crop_reference_from_db(crop, db=db)
    return generate_deterministic_demo_price(
        crop=crop,
        variety=variety,
        state=state,
        district=district,
        market=market,
        reference_price=reference_price if _safe_positive_float(reference_price) is not None else db_ref,
        typical_range=typical_range or db_range,
        history_prices=history_prices or db_hist,
    )
