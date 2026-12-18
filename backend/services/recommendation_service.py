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
    db=None,
) -> dict[str, Any]:
    """Calculate ranked markets + Sell Now vs Wait decision and optionally persist to 'recommendations'."""
    comparison = compare_markets_and_summarize(
        crop_input, wait_days=0, save_history=False, db=db
    )
    crop = comparison["crop"]
    best_market = comparison["bestMarket"]
    runner_up = comparison["runnerUpMarket"]

    decision = evaluate_sell_decision(best_market, crop, crop_input)

    rec_id = None
    if save and best_market:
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
                }
                for m in comparison["markets"]
            ],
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
        "aiExplanation": ai_explanation,
        "language": language,
    }
