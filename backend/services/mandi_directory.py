"""Canonical verified mandi coordinate directory & deterministic demo pricing.

Preserves verbatim the 23 verified coordinate-backed entries (5 Telangana, 18 Andhra Pradesh)
and the 11 AGMARKNET TS/AP mandi directory entries (2 mapped: Bhadrachalam APMC & Darsi APMC,
9 intentionally unmapped AP yards without coordinates).

NEVER invents coordinates, distances, arrivals, historical prices, or live stats.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# 23 verified entries preserved verbatim from NeuralRoots_FrontEnd/src/data/mandiLocationsData.js
PUBLISHED_MANDI_COORDINATES: list[dict[str, Any]] = [
    # ---- Existing verified AGMARKNET-matched entries (preserved verbatim) ----
    {
        "state": "Telangana",
        "district": "Bhadradri Kothagudem",
        "market": "Bhadrachalam APMC",
        "latitude": 17.667206,
        "longitude": 80.892675,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/telangana/khammam/bhadrachalam",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Prakasam",
        "market": "Darsi APMC",
        "latitude": 15.769996,
        "longitude": 79.679447,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/prakasam/darsi",
        "coordinateProvenance": "published_directory_lookup",
    },
    # ---- Telangana: OpenStreetMap mapped Market Yard + BharatKheti verified lookups ----
    {
        "state": "Telangana",
        "district": "Hyderabad",
        "market": "Bowenpally Market Yard",
        "latitude": 17.472352,
        "longitude": 78.497169,
        "coordinateSource": "OpenStreetMap",
        "coordinateSourceUrl": "https://www.openstreetmap.org/way/50657342",
        "coordinateProvenance": "osm_mapped_market_yard",
    },
    {
        "state": "Telangana",
        "district": "Jagtial",
        "market": "Koratla",
        "latitude": 18.8264252,
        "longitude": 78.6991835,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/telangana/karimnagar/koratla",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Telangana",
        "district": "Siddipet",
        "market": "Togguta",
        "latitude": 18.008428,
        "longitude": 78.720313,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/telangana/medak/togguta",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Telangana",
        "district": "Rangareddy",
        "market": "Narsingi",
        "latitude": 17.390011,
        "longitude": 78.357631,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/telangana/ranga-reddy/narsingi",
        "coordinateProvenance": "published_directory_lookup",
    },
    # ---- Andhra Pradesh: OpenStreetMap mapped Market Yard + BharatKheti verified lookups ----
    {
        "state": "Andhra Pradesh",
        "district": "Kurnool",
        "market": "Market Yard Kurnool",
        "latitude": 15.826602,
        "longitude": 78.029313,
        "coordinateSource": "OpenStreetMap",
        "coordinateSourceUrl": "https://www.openstreetmap.org/way/265077165",
        "coordinateProvenance": "osm_mapped_market_yard",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Sri Sathya Sai",
        "market": "Hindupur",
        "latitude": 13.8156,
        "longitude": 77.4975,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/anantapur/hindupur",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Chittoor",
        "market": "Chittoor",
        "latitude": 13.22582022,
        "longitude": 79.10651831,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/chittor/chittoor",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Annamayya",
        "market": "Piler",
        "latitude": 13.65716,
        "longitude": 78.94636,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/chittor/piler",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Tirupati",
        "market": "Srikalahasti",
        "latitude": 13.748454,
        "longitude": 79.690706,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/chittor/srikalahasti",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Annamayya",
        "market": "Vayalapadu",
        "latitude": 13.638631,
        "longitude": 78.632434,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/chittor/vayalapadu",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Dr. B.R. Ambedkar Konaseema",
        "market": "Ambajipeta",
        "latitude": 16.592968,
        "longitude": 81.952466,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/east-godavari/ambajipeta",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Kakinada",
        "market": "Kakinada",
        "latitude": 16.966381,
        "longitude": 82.2478,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/east-godavari/kakinada",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Dr. B.R. Ambedkar Konaseema",
        "market": "Nagaram",
        "latitude": 16.49829,
        "longitude": 81.89381,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/east-godavari/nagaram",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Guntur",
        "market": "Guntur",
        "latitude": 16.291862,
        "longitude": 80.412836,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/guntur/guntur",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Nandyal",
        "market": "Allagadda",
        "latitude": 15.135021,
        "longitude": 78.504479,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/kurnool/allagadda",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Nandyal",
        "market": "Koilkunta",
        "latitude": 15.224198,
        "longitude": 78.320041,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/kurnool/koilkunta",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Nandyal",
        "market": "Nandikotkur",
        "latitude": 15.85789,
        "longitude": 78.28619,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/kurnool/nandikotkur",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Prakasam",
        "market": "Ongole",
        "latitude": 15.532837,
        "longitude": 80.049245,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/prakasam/ongole",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Vizianagaram",
        "market": "Rajam",
        "latitude": 18.455584,
        "longitude": 83.649381,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/srikakulam/rajam",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "Eluru",
        "market": "Bhimadole",
        "latitude": 16.810802,
        "longitude": 81.2637,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/west-godavari/bhimadole",
        "coordinateProvenance": "published_directory_lookup",
    },
    {
        "state": "Andhra Pradesh",
        "district": "West Godavari",
        "market": "Palakole",
        "latitude": 16.514247,
        "longitude": 81.729179,
        "coordinateSource": "BharatKheti",
        "coordinateSourceUrl": "https://www.bharatkheti.com/mandi/andhra-pradesh/west-godavari/palakole",
        "coordinateProvenance": "published_directory_lookup",
    },
]

# 11 unique TS/AP AGMARKNET mandi entries (2 mapped + 9 intentionally unmapped)
AGMARKNET_TS_AP_MANDIS: list[dict[str, str]] = [
    {"id": "ts-bhadrachalam-apmc", "state": "Telangana", "district": "Bhadradri Kothagudem", "market": "Bhadrachalam APMC"},
    {"id": "ap-rapthadu-apmc", "state": "Andhra Pradesh", "district": "Ananthapuramu", "market": "Rapthadu APMC"},
    {"id": "ap-singanamala-apmc", "state": "Andhra Pradesh", "district": "Ananthapuramu", "market": "Singanamala APMC"},
    {"id": "ap-karapa-apmc", "state": "Andhra Pradesh", "district": "Kakinada", "market": "Karapa APMC"},
    {"id": "ap-pithapuram-apmc", "state": "Andhra Pradesh", "district": "Kakinada", "market": "Pithapuram APMC"},
    {"id": "ap-ipur-apmc", "state": "Andhra Pradesh", "district": "Palnadu", "market": "Ipur APMC"},
    {"id": "ap-rampachodvaram-apmc", "state": "Andhra Pradesh", "district": "Polavaram", "market": "Rampachodvaram APMC"},
    {"id": "ap-darsi-apmc", "state": "Andhra Pradesh", "district": "Prakasam", "market": "Darsi APMC"},
    {"id": "ap-maddipadu-apmc", "state": "Andhra Pradesh", "district": "Prakasam", "market": "Maddipadu APMC"},
    {"id": "ap-kanchili-apmc", "state": "Andhra Pradesh", "district": "Srikakulam", "market": "Kanchili APMC"},
    {"id": "ap-mydukur-apmc", "state": "Andhra Pradesh", "district": "YSR Kadapa", "market": "Mydukur APMC"},
]

# Deterministic hub tier multipliers matching frontend mockMandiPrices.js
HUB_TIER_FACTOR: dict[str, float] = {
    "bowenpally market yard": 1.03,
    "guntur": 1.035,
    "market yard kurnool": 1.025,
    "ongole": 1.02,
    "kakinada": 1.02,
    "chittoor": 1.015,
    "hindupur": 1.015,
    "bhadrachalam apmc": 1.01,
    "darsi apmc": 1.01,
    "srikalahasti": 1.01,
    "koratla": 1.005,
}

EXTRA_CROP_DEMO_BASELINES: dict[str, dict[str, Any]] = {
    "cotton": {"referencePricePerQuintal": 8900, "typicalRange": [8200, 9600]},
    "groundnut": {"referencePricePerQuintal": 6800, "typicalRange": [6200, 7600]},
    "maize": {"referencePricePerQuintal": 2250, "typicalRange": [2050, 2480]},
    "chilli": {"referencePricePerQuintal": 14500, "typicalRange": [12800, 16800]},
}

DEMO_PRICE_DISCLAIMER = (
    "Demo prices are simulated for prototype demonstration and are not live market rates."
)


def normalize_mandi_key(value: Any) -> str:
    """Normalize state/district/market names strictly for matching without mutating display names."""
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def make_mandi_match_key(state: Any, district: Any, market: Any) -> str:
    return f"{normalize_mandi_key(state)}||{normalize_mandi_key(district)}||{normalize_mandi_key(market)}"


def make_mandi_id(state: str, district: str, market: str, prefix: str = "mandi") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", f"{state}-{district}-{market}".lower()).strip("-")
    return f"{prefix}-{slug}"


_PUBLISHED_COORDS_MAP: dict[str, dict[str, Any]] = {
    make_mandi_match_key(e["state"], e["district"], e["market"]): e
    for e in PUBLISHED_MANDI_COORDINATES
}


def find_published_coordinates(state: Any, district: Any, market: Any) -> Optional[dict[str, Any]]:
    """Return verified coordinate record strictly when state + district + market match."""
    if not state or not district or not market:
        return None
    return _PUBLISHED_COORDS_MAP.get(make_mandi_match_key(state, district, market))


def attach_published_coordinates(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy enriched with verified coordinates & provenance (never fabricates)."""
    st = doc.get("state")
    dt = doc.get("district")
    mk = doc.get("market") or doc.get("name")
    matched = find_published_coordinates(st, dt, mk)
    if matched:
        return {
            **doc,
            "latitude": matched["latitude"],
            "longitude": matched["longitude"],
            "coordinateSource": matched["coordinateSource"],
            "coordinateSourceUrl": matched["coordinateSourceUrl"],
            "coordinateProvenance": matched["coordinateProvenance"],
            "hasCoordinates": True,
        }
    existing_lat = doc.get("latitude")
    existing_lng = doc.get("longitude")
    has_existing = (
        isinstance(existing_lat, (int, float))
        and isinstance(existing_lng, (int, float))
        and not (existing_lat == 0 and existing_lng == 0)
    )
    return {
        **doc,
        "latitude": existing_lat if has_existing else None,
        "longitude": existing_lng if has_existing else None,
        "coordinateSource": doc.get("coordinateSource") if has_existing else None,
        "coordinateSourceUrl": doc.get("coordinateSourceUrl") if has_existing else None,
        "coordinateProvenance": doc.get("coordinateProvenance") if has_existing else None,
        "hasCoordinates": has_existing,
    }


def _fnv1a_32(text: str) -> int:
    """Stable FNV-1a 32-bit unsigned hash matching frontend mockMandiPrices.js."""
    h = 2166136261
    for ch in text:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    return h


def compute_deterministic_demo_price(
    entry: dict[str, Any],
    crop_id: str,
    reference_price_per_quintal: Optional[float],
    typical_range: Optional[list[float]] = None,
) -> int:
    """Compute deterministic prototype demo price matching frontend mockMandiPrices.js 1:1."""
    cid = str(crop_id or "").lower()
    extra = EXTRA_CROP_DEMO_BASELINES.get(cid)
    if reference_price_per_quintal and reference_price_per_quintal > 0:
        ref = float(reference_price_per_quintal)
        if typical_range and len(typical_range) == 2 and typical_range[0] and typical_range[1]:
            min_p, max_p = float(typical_range[0]), float(typical_range[1])
        else:
            min_p, max_p = round(ref * 0.9), round(ref * 1.12)
    elif extra:
        ref = float(extra["referencePricePerQuintal"])
        min_p, max_p = float(extra["typicalRange"][0]), float(extra["typicalRange"][1])
    else:
        ref = 2400.0
        min_p, max_p = 2160.0, 2688.0

    market_key = normalize_mandi_key(entry["market"])
    h = _fnv1a_32(f"{entry['state']}||{entry['district']}||{entry['market']}||{cid}")
    spread = 0.955 + (h % 91) / 1000.0
    tier = HUB_TIER_FACTOR.get(market_key, 1.0)
    rounded = int(round((ref * spread * tier) / 10.0) * 10)
    return int(min(max_p, max(min_p, rounded)))


def compute_demo_cost_meta(entry: dict[str, Any]) -> tuple[float, float]:
    """Deterministic loadingPerQuintal & marketFeeRate matching frontend mockMandiPrices.js."""
    h = _fnv1a_32(f"meta||{entry['state']}||{entry['district']}||{entry['market']}")
    market_fee_rate = round(0.015 + (h % 3) * 0.0025, 4)
    loading_per_quintal = float(30 + (h % 4) * 3)
    return loading_per_quintal, market_fee_rate


def get_base_directory_entries(
    state: Optional[str] = None,
    district: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return all known TS/AP directory entries (23 mapped + 9 unmapped AP yards)."""
    st_filter = normalize_mandi_key(state)
    dt_filter = normalize_mandi_key(district)

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    for m in AGMARKNET_TS_AP_MANDIS:
        if st_filter and normalize_mandi_key(m["state"]) != st_filter:
            continue
        if dt_filter and normalize_mandi_key(m["district"]) != dt_filter:
            continue
        key = make_mandi_match_key(m["state"], m["district"], m["market"])
        seen.add(key)
        rows.append(
            attach_published_coordinates({
                "id": m["id"],
                "mandiKey": key,
                "name": m["market"],
                "market": m["market"],
                "district": m["district"],
                "state": m["state"],
                "location": f"{m['district']}, {m['state']}",
                "type": "Regional APMC",
                "inAgmarknetDirectory": True,
                "isDirectoryOnly": True,
                "isActualPrice": False,
                "isDemoFallback": False,
            })
        )

    for entry in PUBLISHED_MANDI_COORDINATES:
        if st_filter and normalize_mandi_key(entry["state"]) != st_filter:
            continue
        if dt_filter and normalize_mandi_key(entry["district"]) != dt_filter:
            continue
        key = make_mandi_match_key(entry["state"], entry["district"], entry["market"])
        if key in seen:
            continue
        seen.add(key)
        st_slug = "ts" if entry["state"] == "Telangana" else "ap"
        slug = normalize_mandi_key(entry["market"]).replace(" ", "-")
        rows.append({
            "id": f"dir-{st_slug}-{slug}",
            "mandiKey": key,
            "name": entry["market"],
            "market": entry["market"],
            "district": entry["district"],
            "state": entry["state"],
            "location": f"{entry['district']}, {entry['state']}",
            "type": "Regional APMC" if entry["market"].lower().endswith("apmc") else None,
            "latitude": entry["latitude"],
            "longitude": entry["longitude"],
            "coordinateSource": entry["coordinateSource"],
            "coordinateSourceUrl": entry["coordinateSourceUrl"],
            "coordinateProvenance": entry["coordinateProvenance"],
            "hasCoordinates": True,
            "inAgmarknetDirectory": False,
            "isDirectoryOnly": True,
            "isActualPrice": False,
            "isDemoFallback": False,
        })

    return rows
