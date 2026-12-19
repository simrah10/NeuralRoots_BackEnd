"""Recommendation service combining Python financial logic with MongoDB persistence."""

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from pymongo.errors import PyMongoError

from database.db import DatabaseConnectionError, get_db, parse_object_id
from services.calculation_service import evaluate_sell_decision
from services.market_service import compare_markets_and_summarize

logger = logging.getLogger(__name__)


def generate_recommendation(
    crop_input: dict[str, Any],
    language: str = "en",
    save: bool = True,
    ai_explanation: Optional[str] = None,
    comparison_id: Optional[str] = None,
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
    """Calculate ranked markets + Sell Now vs Wait decision and optionally persist to 'recommendations'."""
    comparison = compare_markets_and_summarize(
        crop_input,
        wait_days=0,
        save_history=False,
        use_mandi_data=use_mandi_data,
        include_all_locations=include_all_locations,
        include_demo_fallback=include_demo_fallback,
        demo_source=demo_source,
        state=state,
        district=district,
        market=market,
        variety=variety,
        grade=grade,
        arrival_date=arrival_date,
        cost_params=cost_params,
        db=db,
    )
    crop = comparison["crop"]
    best_market = comparison["bestMarket"]
    runner_up = comparison["runnerUpMarket"]
    data_source_info = comparison.get("dataSourceInfo")

    decision = evaluate_sell_decision(best_market, crop, crop_input) if best_market else None

    rec_id = None
    if save and best_market and decision:
        doc = {
            "comparisonRef": parse_object_id(comparison_id) if comparison_id else None,
            "cropId": crop["id"],
            "cropName": crop["name"],
            "bestMarketId": best_market["id"],
            "recommendedMarket": best_market["name"],
            "netProceeds": decision["sellNow"]["netProceeds"],
            "action": decision["action"],
            "headline": decision["headline"],
            "recommendedDays": decision["recommendedDays"],
            "estimatedDifference": decision["estimatedDifference"],
            "sellNowVsWait": decision,
            "marketComparisons": [
                {
                    "id": m["id"],
                    "name": m["name"],
                    "netProceeds": m["netProceeds"],
                    "netRank": m["netRank"],
                    "pricePerQuintal": m["pricePerQuintal"],
                    "isActualPrice": m.get("isActualPrice", False),
                    "priceDate": m.get("priceDate"),
                    "dataSource": m.get("dataSource"),
                }
                for m in comparison["markets"]
            ],
            "dataSourceInfo": data_source_info,
            "aiExplanation": ai_explanation,
            "language": language,
            "createdAt": datetime.now(timezone.utc),
        }
        try:
            target_db = db if db is not None else get_db()
            res = target_db["recommendations"].insert_one(doc)
            rec_id = str(res.inserted_id)
        except PyMongoError as exc:
            logger.error("MongoDB error in generate_recommendation: %s", type(exc).__name__)
            raise DatabaseConnectionError() from exc

    return {
        "recommendationId": rec_id,
        "crop": crop,
        "bestMarket": best_market,
        "runnerUpMarket": runner_up,
        "allMarkets": comparison["markets"],
        "decision": decision,
        "dataSourceInfo": data_source_info,
        "aiExplanation": ai_explanation,
        "language": language,
    }
