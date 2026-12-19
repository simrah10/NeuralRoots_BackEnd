"""Pure calculation engine ported 1:1 from frontend src/utils/calculations.js.

Preserves exact formulas, unit conversions, JS Math.round() semantics, and business rules.
"""

import math
from typing import Any, Optional

from utils.formatters import format_indian_number, js_round, js_to_fixed

QUALITY_GRADES = [
    {
        "id": "A",
        "label": "Grade A (Premium)",
        "description": "Clean, uniform size, low moisture, minimal defects",
        "priceMultiplier": 1.06,
    },
    {
        "id": "B",
        "label": "Grade B (Standard)",
        "description": "Good marketable quality, minor size variation",
        "priceMultiplier": 1.0,
    },
    {
        "id": "C",
        "label": "Grade C (Fair / Mixed)",
        "description": "Mixed sizes or higher moisture; best sold promptly",
        "priceMultiplier": 0.91,
    },
]

STORAGE_OPTIONS = [
    {
        "id": "proper",
        "label": "Proper Storage / Cold Room",
        "description": "Protected, dry, ventilated, or cold-stored facility",
    },
    {
        "id": "basic",
        "label": "Basic Home Storage",
        "description": "Covered room or shed with limited climate control",
    },
    {
        "id": "none",
        "label": "No Storage Available",
        "description": "Open or temporary holding; best to sell soon",
    },
]

TERM_EXPLANATIONS = {
    "netProceeds": "Estimated money left in your hand after subtracting transport, loading, mandi fees, storage, and spoilage losses.",
    "grossRevenue": "Total sale value before any expenses: selling price multiplied by your crop quantity.",
    "transportCost": "Estimated vehicle hire and fuel expense from your location to the market yard.",
    "loadingCost": "Wages paid for loading sacks at the farm and unloading/weighing them at the market.",
    "marketFees": "Estimated APMC/mandi cess, weighing, and commission charges as a percentage of sale value.",
    "storageCost": "Cost of keeping your produce in a room, warehouse, or cold store while waiting to sell.",
    "spoilageLoss": "Estimated value lost due to drying, bruising, moisture, or decay during transit and waiting.",
    "priceEstimate": "All future prices are sample estimates—never guaranteed live rates.",
}


def get_grade_by_id(grade_id: str) -> dict[str, Any]:
    for g in QUALITY_GRADES:
        if g["id"] == grade_id:
            return g
    return QUALITY_GRADES[1]


def to_quintals(quantity: Any, unit: str) -> float:
    """Convert entered quantity into quintals (1 quintal = 100 kg)."""
    try:
        num = float(quantity)
    except (TypeError, ValueError):
        num = 0.0
    if math.isnan(num):
        num = 0.0
    return num / 100.0 if unit == "kg" else num


def from_quintals(quintals: float, unit: str) -> float:
    """Format quantity back to kg or quintals."""
    return quintals * 100.0 if unit == "kg" else quintals


def calculate_market_breakdown(
    market: dict[str, Any],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    options: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Calculate estimated net proceeds for a single market given farmer inputs."""
    opts = options or {}
    grade = get_grade_by_id(crop_input.get("qualityGrade", "B"))
    quantity_quintals = max(0.1, to_quintals(crop_input.get("quantity", 0), crop_input.get("unit", "quintals")))
    wait_days = max(0, float(opts.get("waitDays", 0) or 0))
    storage_type = crop_input.get("storageAvailability") or "basic"

    market_factor = market.get("priceFactorByCrop", {}).get(crop["id"], 1.0)
    base_price_per_quintal = crop["referencePricePerQuintal"] * market_factor * grade["priceMultiplier"]
    override_price = opts.get("overridePricePerQuintal")
    price_per_quintal = js_round(override_price if override_price is not None else base_price_per_quintal)

    gross_revenue = js_round(price_per_quintal * quantity_quintals)

    override_transport = opts.get("overrideTransportCost")
    raw_transport = (
        override_transport
        if override_transport is not None
        else (market["transportBaseFee"] + market["distanceKm"] * market["transportPerKmPerQuintal"] * quantity_quintals)
    )
    transport_cost = js_round(raw_transport)
    loading_cost = js_round(market["loadingPerQuintal"] * quantity_quintals)
    market_fees = js_round(gross_revenue * market["marketFeeRate"])

    storage_per_day = crop["storageCostPerQuintalPerDay"].get(storage_type, 0)
    override_storage = opts.get("overrideStorageCost")
    storage_cost = js_round(
        override_storage if override_storage is not None else (storage_per_day * quantity_quintals * wait_days)
    )

    transit_spoilage_rate = (
        min(0.04, market["distanceKm"] * 0.00022)
        if crop["category"] == "Vegetable"
        else min(0.01, market["distanceKm"] * 0.00004)
    )
    storage_spoilage_rate = crop["dailySpoilageRate"].get(storage_type, 0.002) * wait_days

    if opts.get("overrideSpoilagePct") is not None:
        combined_spoilage_pct = max(0.0, min(50.0, float(opts["overrideSpoilagePct"])))
    else:
        combined_spoilage_pct = (transit_spoilage_rate + storage_spoilage_rate) * 100.0

    spoilage_loss = js_round(gross_revenue * (combined_spoilage_pct / 100.0))

    total_expenses = transport_cost + loading_cost + market_fees + storage_cost + spoilage_loss
    net_proceeds = js_round(gross_revenue - total_expenses)
    net_per_quintal = js_round(net_proceeds / quantity_quintals)

    return {
        **market,
        "pricePerQuintal": price_per_quintal,
        "pricePerKg": js_to_fixed(price_per_quintal / 100.0, 2),
        "quantityQuintals": quantity_quintals,
        "grossRevenue": gross_revenue,
        "transportCost": transport_cost,
        "loadingCost": loading_cost,
        "marketFees": market_fees,
        "storageCost": storage_cost,
        "spoilagePct": js_to_fixed(combined_spoilage_pct, 1),
        "spoilageLoss": spoilage_loss,
        "totalExpenses": total_expenses,
        "netProceeds": net_proceeds,
        "netPerQuintal": net_per_quintal,
        "waitDays": wait_days,
        "expenseRatioPct": js_to_fixed((total_expenses / gross_revenue) * 100.0, 1) if gross_revenue > 0 else 0,
    }


def compare_all_markets(
    markets: list[dict[str, Any]],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days: float = 0,
    sort_by: str = "netProceeds",
    market_type: str = "All",
) -> list[dict[str, Any]]:
    """Compare all available markets, rank by netProceeds, and optionally filter/sort."""
    results = [
        calculate_market_breakdown(m, crop, crop_input, {"waitDays": wait_days})
        for m in markets
    ]
    ranked_by_net = sorted(results, key=lambda x: x["netProceeds"], reverse=True)
    ranked = [{**item, "netRank": idx + 1} for idx, item in enumerate(ranked_by_net)]

    if market_type and market_type != "All":
        ranked = [m for m in ranked if m["type"] == market_type]

    if sort_by == "distanceKm":
        ranked = sorted(ranked, key=lambda x: x["distanceKm"])
    elif sort_by == "pricePerQuintal":
        ranked = sorted(ranked, key=lambda x: x["pricePerQuintal"], reverse=True)
    # default netProceeds is already sorted descending

    return ranked


def _build_risks(crop: dict[str, Any], storage_type: str, wait_days: int, safe_shelf_days: int) -> list[dict[str, str]]:
    risks: list[dict[str, str]] = []

    if crop["category"] == "Vegetable":
        risks.append({
            "level": "high",
            "title": "High Spoilage Sensitivity",
            "detail": f"{crop['name']} loses weight and freshness quickly. Buyers may discount bruised or soft crates.",
        })
    else:
        risks.append({
            "level": "moderate",
            "title": "Moisture & Pest Management",
            "detail": f"Check stored {crop['name'].lower()} sacks regularly to prevent dampness or insect damage.",
        })

    if storage_type == "none":
        risks.append({
            "level": "high",
            "title": "No Dedicated Storage",
            "detail": "Without covered, ventilated storage, rain or heat exposure can quickly cut saleable quantity.",
        })
    elif storage_type == "basic" and wait_days > safe_shelf_days * 0.5:
        risks.append({
            "level": "moderate",
            "title": "Approaching Basic Storage Limit",
            "detail": f"Basic home storage may not preserve peak Grade A quality beyond ~{js_round(safe_shelf_days * 0.6)} days.",
        })

    risks.append({
        "level": "high" if crop["trendDirection"] == "volatile" else "moderate",
        "title": "Price Uncertainty",
        "detail": (
            "Recent sample prices moved sharply. Sudden arrivals from nearby districts can lower rates quickly."
            if crop["trendDirection"] == "volatile"
            else "All projected future prices are estimates only—higher regional supply or policy shifts can change rates."
        ),
    })

    return risks


def calculate_mandi_sell_breakdown(
    market_entry: dict[str, Any],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
    wait_days: float = 0,
    override_price_per_quintal: Optional[float] = None,
) -> dict[str, Any]:
    """Compute breakdown for an actual AGMARKNET mandi market without applying sample multipliers."""
    quantity_quintals = max(0.1, to_quintals(crop_input.get("quantity", 0), crop_input.get("unit", "quintals")))
    wait = max(0.0, float(wait_days or 0))
    storage_type = crop_input.get("storageAvailability") or "basic"

    base_price = market_entry.get("pricePerQuintal", market_entry.get("referenceModalPrice", 0))
    price_per_quintal = js_round(override_price_per_quintal if override_price_per_quintal is not None else base_price)
    gross_revenue = js_round(price_per_quintal * quantity_quintals)

    raw_transport = market_entry.get("transportCost")
    has_transport = isinstance(raw_transport, (int, float))
    transport_cost_calc = max(0, js_round(raw_transport)) if has_transport else 0
    loading_cost = max(0, js_round(market_entry.get("loadingCost", 0)))
    unloading_cost = max(0, js_round(market_entry.get("unloadingCost", 0)))
    market_fees = max(0, js_round(gross_revenue * float(market_entry.get("marketFeeRate", 0.02))))
    other_costs = max(0, js_round(market_entry.get("otherCosts", 0)))

    storage_per_day = crop["storageCostPerQuintalPerDay"].get(storage_type, 0)
    storage_cost = max(0, js_round(storage_per_day * quantity_quintals * wait))

    raw_dist = market_entry.get("distanceKm")
    safe_dist = float(raw_dist) if isinstance(raw_dist, (int, float)) and raw_dist > 0 else 0.0
    transit_spoilage_rate = (
        min(0.04, safe_dist * 0.00022)
        if crop["category"] in ("Vegetable", "Fruit")
        else min(0.01, safe_dist * 0.00004)
    )
    storage_spoilage_rate = crop["dailySpoilageRate"].get(storage_type, 0.002) * wait
    combined_spoilage_pct = (transit_spoilage_rate + storage_spoilage_rate) * 100.0
    spoilage_loss = max(0, js_round(gross_revenue * (combined_spoilage_pct / 100.0)))

    total_expenses = (
        transport_cost_calc + loading_cost + unloading_cost + market_fees + storage_cost + spoilage_loss + other_costs
    )
    net_proceeds = js_round(gross_revenue - total_expenses)
    net_per_quintal = js_round(net_proceeds / quantity_quintals)

    return {
        **market_entry,
        "pricePerQuintal": price_per_quintal,
        "pricePerKg": js_to_fixed(price_per_quintal / 100.0, 2),
        "quantityQuintals": quantity_quintals,
        "grossRevenue": gross_revenue,
        "transportCost": transport_cost_calc if has_transport else None,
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


def evaluate_sell_decision(
    best_market: dict[str, Any],
    crop: dict[str, Any],
    crop_input: dict[str, Any],
) -> dict[str, Any]:
    """Evaluate 'Sell Now vs Wait' for the top-ranked market."""
    try:
        max_wait = max(0, int(float(crop_input.get("maxWaitDays") or 0)))
    except (TypeError, ValueError):
        max_wait = 0

    storage_type = crop_input.get("storageAvailability") or "basic"
    safe_shelf_days = int(crop["shelfLifeDays"].get(storage_type, 10))

    candidate_wait_days = min(
        max_wait,
        max(0, min(int(crop["peakWaitDay"]), math.floor(safe_shelf_days * 0.7))),
    )

    use_mandi_breakdown = bool(best_market.get("isActualPrice")) or bool(best_market.get("isMappedDemo"))
    sell_now = (
        calculate_mandi_sell_breakdown(best_market, crop, crop_input, wait_days=0)
        if use_mandi_breakdown
        else calculate_market_breakdown(best_market, crop, crop_input, {"waitDays": 0})
    )

    # Do not fabricate upward/downward future trends when only a single mandi date exists
    if best_market.get("isActualPrice") and crop.get("trendBasis") == "insufficient_history":
        date_display = best_market.get("priceDateDisplay") or best_market.get("priceDate") or "the reported date"
        freshness_note = (
            f"Based on actual AGMARKNET {best_market.get('priceBasis', 'modal price').replace('_', ' ')} "
            f"from {date_display}."
        )
        return {
            "action": "sell_now",
            "headline": "Sell Now (Insufficient Multi-Day Trend Data)",
            "recommendedDays": 0,
            "sellNow": sell_now,
            "waitOption": None,
            "estimatedDifference": 0,
            "reason": (
                f"{freshness_note} Only a single arrival date is available in the imported dataset, so no future "
                f"price gain is projected. Compare estimated net earnings across nearby mandis before selling."
            ),
            "risks": [
                {
                    "level": "moderate",
                    "title": "Single-Date Price Snapshot",
                    "detail": "More historical arrival dates are required to estimate short-term price trends reliably.",
                },
                *_build_risks(crop, storage_type, 0, safe_shelf_days),
            ],
        }

    if candidate_wait_days < 2:
        reason = (
            "You prefer selling within 1 day, so selling immediately at the top-ranked market locks in the best available net proceeds."
            if max_wait < 2
            else f"{crop['name']} has limited safe holding time with your current storage setup. Selling now avoids spoilage deductions."
        )
        return {
            "action": "sell_now",
            "headline": "Sell Now Recommended",
            "recommendedDays": 0,
            "sellNow": sell_now,
            "waitOption": None,
            "estimatedDifference": 0,
            "reason": reason,
            "risks": _build_risks(crop, storage_type, 0, safe_shelf_days),
        }

    daily_pct = crop["waitGainPerDayPct"]
    est_gain_multiplier = 1.0 + (daily_pct * candidate_wait_days) / 100.0
    est_future_price = js_round(sell_now["pricePerQuintal"] * est_gain_multiplier)

    wait_option = (
        calculate_mandi_sell_breakdown(
            best_market,
            crop,
            crop_input,
            wait_days=candidate_wait_days,
            override_price_per_quintal=est_future_price,
        )
        if use_mandi_breakdown
        else calculate_market_breakdown(
            best_market,
            crop,
            crop_input,
            {"waitDays": candidate_wait_days, "overridePricePerQuintal": est_future_price},
        )
    )

    diff = wait_option["netProceeds"] - sell_now["netProceeds"]
    meaningful_threshold = max(500.0, sell_now["grossRevenue"] * 0.012)
    should_wait = diff >= meaningful_threshold and crop["trendDirection"] != "volatile"

    if should_wait:
        reason = (
            f"Sample trend data for {crop['name']} leans gently upward. Even after deducting estimated storage and spoilage costs "
            f"for {candidate_wait_days} days, holding could add about ₹{format_indian_number(diff)}—though future prices are never guaranteed."
        )
    elif diff > 0:
        reason = (
            f"The estimated extra gain from waiting {candidate_wait_days} days (about ₹{format_indian_number(diff)}) "
            f"is small compared to storage, spoilage, and price-drop risk. Selling now is safer."
        )
    else:
        reason = (
            f"Storage costs, spoilage loss, and sample price movement are estimated to reduce your net proceeds by about "
            f"₹{format_indian_number(abs(diff))} if you wait {candidate_wait_days} days."
        )

    return {
        "action": "wait" if should_wait else "sell_now",
        "headline": f"Consider Waiting ~{candidate_wait_days} Days (Estimate)" if should_wait else "Sell Now Recommended",
        "recommendedDays": candidate_wait_days if should_wait else 0,
        "sellNow": sell_now,
        "waitOption": wait_option,
        "estimatedDifference": diff,
        "estFuturePrice": est_future_price,
        "reason": reason,
        "risks": _build_risks(crop, storage_type, candidate_wait_days, safe_shelf_days),
    }


def calculate_simulation(
    price_per_quintal: float,
    quantity_quintals: float,
    transport_cost: float,
    storage_cost: float,
    spoilage_pct: float,
    loading_per_quintal: float = 36,
    market_fee_rate: float = 0.02,
) -> dict[str, Any]:
    """Compute interactive What-If scenario values directly from slider controls."""
    qty = max(0.1, float(quantity_quintals or 0))
    price = max(100.0, float(price_per_quintal or 0))
    gross_revenue = js_round(price * qty)
    loading_cost = js_round(float(loading_per_quintal) * qty)
    market_fees = js_round(gross_revenue * float(market_fee_rate))
    safe_transport = max(0, js_round(float(transport_cost or 0)))
    safe_storage = max(0, js_round(float(storage_cost or 0)))
    safe_spoilage_pct = max(0.0, min(50.0, float(spoilage_pct or 0)))
    spoilage_loss = js_round(gross_revenue * (safe_spoilage_pct / 100.0))

    total_expenses = safe_transport + loading_cost + market_fees + safe_storage + spoilage_loss
    net_proceeds = js_round(gross_revenue - total_expenses)
    net_per_quintal = js_round(net_proceeds / qty)

    return {
        "grossRevenue": gross_revenue,
        "transportCost": safe_transport,
        "loadingCost": loading_cost,
        "marketFees": market_fees,
        "storageCost": safe_storage,
        "spoilagePct": safe_spoilage_pct,
        "spoilageLoss": spoilage_loss,
        "totalExpenses": total_expenses,
        "netProceeds": net_proceeds,
        "netPerQuintal": net_per_quintal,
        "profitMarginPct": js_to_fixed((net_proceeds / gross_revenue) * 100.0, 1) if gross_revenue > 0 else 0,
    }
