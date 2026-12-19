"""Google Gemini AI assistant text routes with MongoDB chat_history persistence."""

import logging
from datetime import datetime, timezone

from flask import Blueprint, request
from pymongo import DESCENDING

from config import Config
from database.db import get_db, serialize_doc
from services.calculation_service import evaluate_sell_decision
from services.gemini_service import (
    GeminiServiceError,
    analyze_market_comparison,
    answer_farmer_question,
    explain_recommendation,
    is_gemini_configured,
)
from services.market_price_service import (
    PRICE_UNIT,
    resolve_distance_and_transport,
    resolve_market_price,
)
from services.market_service import compare_markets_and_summarize
from utils.formatters import api_error, api_success
from utils.validators import VALID_LANGUAGES

logger = logging.getLogger(__name__)

ai_bp = Blueprint("ai", __name__)


def save_chat_history(
    question: str,
    answer: str,
    language: str,
    is_voice: bool = False,
    crop_id: str | None = None,
) -> str | None:
    """Persist chat Q&A to MongoDB chat_history collection without failing the AI response."""
    try:
        db = get_db()
        res = db["chat_history"].insert_one({
            "question": question,
            "answer": answer,
            "language": language,
            "isVoice": is_voice,
            "cropId": crop_id,
            "createdAt": datetime.now(timezone.utc),
        })
        return str(res.inserted_id)
    except Exception as exc:
        logger.warning("Could not persist chat_history: %s", type(exc).__name__)
        return None


def _build_verified_context(payload: dict) -> dict:
    """Build verified calculation context from cropInput or supplied context."""
    crop_input = payload.get("cropInput")
    if isinstance(crop_input, dict) and crop_input.get("cropId"):
        comp = compare_markets_and_summarize(crop_input, wait_days=0, save_history=False)
        best = comp["bestMarket"]
        decision = evaluate_sell_decision(best, comp["crop"], crop_input) if best else None
        market_price_fallback = None
        if not comp["markets"] or not any(m.get("isActualPrice") is True and not m.get("isDemoFallback") for m in comp["markets"]):
            market_price_fallback = resolve_market_price(
                crop=crop_input.get("cropId"),
                variety=crop_input.get("variety"),
                state=crop_input.get("state"),
                district=crop_input.get("district"),
                market=crop_input.get("market"),
                include_demo_fallback=True,
            )
        farmer_location = str(crop_input.get("location") or "").strip()
        if not farmer_location:
            farmer_location = ", ".join(
                p for p in [crop_input.get("market"), crop_input.get("district"), crop_input.get("state")] if p
            )

        def _enrich_ranked_market(m: dict) -> dict:
            is_actual = m.get("isActualPrice") is True and m.get("isDemoFallback") is not True
            data_class = "REAL" if is_actual else "DEMO"
            had_transport = (
                isinstance(m.get("transportCost"), (int, float))
                and m["transportCost"] >= 0
            )
            dist_km, transport_cost = resolve_distance_and_transport(m, farmer_location=farmer_location)

            # Fill missing price details solely through centralized resolve_market_price()
            min_p = m.get("minPrice")
            max_p = m.get("maxPrice")
            modal_p = m.get("modalPrice")
            variety_val = m.get("variety")
            avail_qty = m.get("availableQuantityQuintals")
            arrival_date = m.get("arrivalDate") or m.get("priceDate")
            if min_p is None or max_p is None or modal_p is None:
                resolved_price = resolve_market_price(
                    crop=m.get("commodityNormalized") or m.get("commodity") or comp["crop"]["id"],
                    variety=variety_val or crop_input.get("variety"),
                    state=m.get("state") or crop_input.get("state"),
                    district=m.get("district") or crop_input.get("district"),
                    market=m.get("market") or m.get("name"),
                    include_demo_fallback=True,
                )
                if resolved_price:
                    if not is_actual:
                        min_p = min_p if min_p is not None else resolved_price.get("minPrice")
                        max_p = max_p if max_p is not None else resolved_price.get("maxPrice")
                        modal_p = modal_p if modal_p is not None else (m.get("pricePerQuintal") or resolved_price.get("modalPrice"))
                        avail_qty = avail_qty if avail_qty is not None else resolved_price.get("availableQuantityQuintals")
                        arrival_date = arrival_date or resolved_price.get("arrivalDate")
                    variety_val = variety_val or resolved_price.get("variety")

            total_expenses = float(m.get("totalExpenses") or 0)
            net_proceeds = float(m.get("netProceeds") or 0)
            net_per_quintal = float(m.get("netPerQuintal") or 0)
            gross_revenue = float(m.get("grossRevenue") or 0)
            qty_quintals = float(m.get("quantityQuintals") or 0)

            # Incorporate resolved transport ONCE when raw record omitted it
            if not had_transport and transport_cost > 0:
                non_transport = (
                    float(m.get("loadingCost") or 0)
                    + float(m.get("unloadingCost") or 0)
                    + float(m.get("marketFees") or 0)
                    + float(m.get("storageCost") or 0)
                    + float(m.get("spoilageLoss") or 0)
                    + float(m.get("otherCosts") or 0)
                )
                total_expenses = round(non_transport + transport_cost)
                net_proceeds = round(gross_revenue - total_expenses)
                net_per_quintal = round(net_proceeds / qty_quintals) if qty_quintals > 0 else net_proceeds

            return {
                "rank": m["netRank"],
                "name": m["name"],
                "crop": m.get("commodityNormalized") or m.get("commodity") or comp["crop"]["name"],
                "variety": variety_val,
                "type": m["type"],
                "distanceKm": dist_km,
                "minPrice": min_p,
                "maxPrice": max_p,
                "modalPrice": modal_p if modal_p is not None else m.get("pricePerQuintal"),
                "pricePerQuintal": m["pricePerQuintal"],
                "priceUnit": m.get("priceUnit") or PRICE_UNIT,
                "availableQuantityQuintals": avail_qty,
                "arrivalDate": arrival_date,
                "priceDate": arrival_date,
                "priceType": data_class,
                "dataSourceClassification": data_class,
                "isActualPrice": is_actual,
                "isDemoFallback": not is_actual,
                "priceSource": m.get("priceSource") or m.get("dataSource"),
                "dataSource": m.get("dataSource"),
                "disclaimer": m.get("disclaimer"),
                "grossRevenue": m["grossRevenue"],
                "transportCost": transport_cost,
                "loadingCost": m["loadingCost"],
                "unloadingCost": m.get("unloadingCost", 0),
                "marketFees": m["marketFees"],
                "storageCost": m["storageCost"],
                "otherCosts": m.get("otherCosts", 0),
                "spoilagePct": m["spoilagePct"],
                "spoilageLoss": m["spoilageLoss"],
                "totalExpenses": total_expenses,
                "netProceeds": net_proceeds,
                "netPerQuintal": net_per_quintal,
                "paymentSpeed": m["paymentSpeed"],
            }

        return {
            "farmerInput": crop_input,
            "crop": {
                "id": comp["crop"]["id"],
                "name": comp["crop"]["name"],
                "category": comp["crop"]["category"],
                "referencePricePerQuintal": comp["crop"]["referencePricePerQuintal"],
                "trendDirection": comp["crop"]["trendDirection"],
                "trend7DayPct": comp["crop"]["trend7DayPct"],
                "tip": comp["crop"]["tip"],
            },
            "dataSourceInfo": comp.get("dataSourceInfo"),
            "marketPriceFallback": market_price_fallback,
            "rankedMarkets": [_enrich_ranked_market(m) for m in comp["markets"]],
            "sellDecision": {
                "action": decision["action"],
                "headline": decision["headline"],
                "recommendedDays": decision["recommendedDays"],
                "estimatedDifference": decision["estimatedDifference"],
                "reason": decision["reason"],
            } if decision else None,
        }
    return payload.get("context") if isinstance(payload.get("context"), dict) else {}


@ai_bp.route("/api/assistant/status", methods=["GET"])
def ai_status():
    configured = is_gemini_configured()
    return api_success({
        "configured": configured,
        "provider": "google_gemini",
        "model": Config.GEMINI_MODEL,
        "manualFormAvailable": True,
        "features": {
            "chat": configured,
            "voice": configured,
            "analyze": configured,
            "explainRecommendation": configured,
            "cropSession": configured,
        },
        "message": (
            "Google Gemini AI is configured and ready."
            if configured
            else "Gemini API key is not configured yet. Market data, comparisons, recommendations, and manual Sell My Crop work normally."
        ),
    })


@ai_bp.route("/api/assistant/history", methods=["GET"])
def get_chat_history():
    try:
        limit = min(50, max(1, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        limit = 20
    db = get_db()
    docs = list(db["chat_history"].find().sort("createdAt", DESCENDING).limit(limit))
    return api_success({"history": [serialize_doc(d) for d in docs]})


@ai_bp.route("/api/assistant/chat", methods=["POST"])
def assistant_chat():
    payload = request.get_json(silent=True) or {}
    question = str(payload.get("question") or "").strip()
    if not question:
        return api_error("Please enter a question for the AI assistant.", 400)
    if len(question) > 1000:
        return api_error("Question is too long (max 1000 characters).", 400)

    language = str(payload.get("language") or "en").strip().lower()
    if language not in VALID_LANGUAGES:
        language = "en"

    history = payload.get("history") if isinstance(payload.get("history"), list) else None

    try:
        context_data = _build_verified_context(payload)
        result = answer_farmer_question(
            question=question,
            context_data=context_data,
            language=language,
            history=history,
        )
        crop_id = (payload.get("cropInput") or {}).get("cropId") if isinstance(payload.get("cropInput"), dict) else None
        chat_id = save_chat_history(
            question=question,
            answer=result["answer"],
            language=language,
            is_voice=False,
            crop_id=crop_id,
        )
        result["chatId"] = chat_id
        return api_success(result)
    except GeminiServiceError as exc:
        return api_error(
            exc.message,
            exc.status_code,
            details={"code": exc.code, "fallbackAvailable": True, **exc.to_sanitized_details()},
        )
    except ValueError as exc:
        return api_error(str(exc), 400)


@ai_bp.route("/api/assistant/analyze", methods=["POST"])
def assistant_analyze():
    payload = request.get_json(silent=True) or {}
    language = str(payload.get("language") or "en").strip().lower()
    if language not in VALID_LANGUAGES:
        language = "en"

    try:
        context_data = _build_verified_context(payload)
        if not context_data:
            return api_error("Please provide cropInput or market comparison context.", 400)
        result = analyze_market_comparison(context_data=context_data, language=language)
        return api_success(result)
    except GeminiServiceError as exc:
        return api_error(
            exc.message,
            exc.status_code,
            details={"code": exc.code, "fallbackAvailable": True, **exc.to_sanitized_details()},
        )
    except ValueError as exc:
        return api_error(str(exc), 400)


@ai_bp.route("/api/assistant/explain-recommendation", methods=["POST"])
def assistant_explain_recommendation():
    payload = request.get_json(silent=True) or {}
    language = str(payload.get("language") or "en").strip().lower()
    if language not in VALID_LANGUAGES:
        language = "en"

    try:
        context_data = _build_verified_context(payload)
        if not context_data:
            return api_error("Please provide cropInput or recommendation context.", 400)
        result = explain_recommendation(context_data=context_data, language=language)
        return api_success(result)
    except GeminiServiceError as exc:
        return api_error(
            exc.message,
            exc.status_code,
            details={"code": exc.code, "fallbackAvailable": True, **exc.to_sanitized_details()},
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
