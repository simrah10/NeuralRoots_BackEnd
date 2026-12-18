"""Google Gemini AI integration using the official google-genai Python SDK."""

import json
import logging
from typing import Any, Optional

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from config import Config

logger = logging.getLogger(__name__)

NEURALROOTS_SYSTEM_INSTRUCTION = (
    "You are NeuralRoots, a helpful agricultural market-selling assistant. "
    "Understand farmers' questions and respond in simple, practical language. "
    "Help farmers compare markets, understand selling expenses and make informed selling decisions. "
    "Never invent market prices or guarantee profits. "
    "Use only verified information supplied by the application. "
    "If information is missing, clearly say so."
)

LANGUAGE_LABELS = {
    "en": "English",
    "hi": "Hindi (simple everyday Hindi)",
    "te": "Telugu (simple everyday Telugu)",
    "mr": "Marathi (simple everyday Marathi)",
    "pa": "Punjabi (simple everyday Punjabi)",
    "ta": "Tamil (simple everyday Tamil)",
}


class GeminiServiceError(Exception):
    """Structured error raised when Gemini cannot complete a request."""

    def __init__(self, message: str, code: str = "ai_unavailable", status_code: int = 503):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def is_gemini_configured() -> bool:
    key = Config.GEMINI_API_KEY
    return bool(key and key != "your_gemini_api_key_here")


def _get_client() -> genai.Client:
    if not is_gemini_configured():
        raise GeminiServiceError(
            "Gemini API key is not configured. Non-AI calculations continue working normally.",
            code="missing_api_key",
            status_code=503,
        )
    return genai.Client(api_key=Config.GEMINI_API_KEY)


def _language_directive(language: str) -> str:
    label = LANGUAGE_LABELS.get(language, "English")
    return (
        f"Respond in {label}. Use simple, practical, farmer-friendly wording without unnecessary "
        "technical or financial jargon. Keep all numbers strictly grounded in the supplied data."
    )


def _build_context_block(context_data: dict[str, Any]) -> str:
    """Serialize verified application data so Gemini only cites provided numbers."""
    return json.dumps(context_data, ensure_ascii=False, indent=2)


def _generate_text(prompt: str, response_mime_type: Optional[str] = None) -> str:
    client = _get_client()
    config_kwargs: dict[str, Any] = {
        "system_instruction": NEURALROOTS_SYSTEM_INSTRUCTION,
        "temperature": 0.3,
    }
    if response_mime_type:
        config_kwargs["response_mime_type"] = response_mime_type

    try:
        response = client.models.generate_content(
            model=Config.GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(**config_kwargs),
        )
    except genai_errors.APIError as exc:
        status = getattr(exc, "code", 502) or 502
        msg_lower = str(exc).lower()
        if status == 429 or "quota" in msg_lower or "rate" in msg_lower:
            raise GeminiServiceError(
                "Gemini API quota or rate limit reached. Please try again shortly.",
                code="quota_exceeded",
                status_code=429,
            ) from exc
        if status in (401, 403) or "api key" in msg_lower:
            raise GeminiServiceError(
                "Gemini API key is invalid or unauthorized.",
                code="invalid_api_key",
                status_code=503,
            ) from exc
        raise GeminiServiceError(
            "Unable to reach Gemini AI service right now.",
            code="api_error",
            status_code=502,
        ) from exc
    except TimeoutError as exc:
        raise GeminiServiceError(
            "Gemini AI request timed out. Please try again.",
            code="timeout",
            status_code=504,
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected Gemini error")
        raise GeminiServiceError(
            "AI assistant is temporarily unavailable. Market calculations still work normally.",
            code="network_or_unknown",
            status_code=503,
        ) from exc

    text = getattr(response, "text", None)
    if not text or not str(text).strip():
        raise GeminiServiceError(
            "Gemini returned an empty response.",
            code="invalid_response",
            status_code=502,
        )
    return str(text).strip()


def answer_farmer_question(
    question: str,
    context_data: dict[str, Any],
    language: str = "en",
) -> dict[str, Any]:
    """Answer a farmer's typed question grounded strictly in calculated market data."""
    prompt = (
        f"{_language_directive(language)}\n\n"
        "Verified NeuralRoots application data (sample reference rates and Python-calculated numbers):\n"
        f"{_build_context_block(context_data)}\n\n"
        f"Farmer's question: {question}\n\n"
        "Instructions:\n"
        "- Answer clearly in 3-5 short sentences or bullet points.\n"
        "- Only use prices, expenses, distances, and net proceeds from the verified data above.\n"
        "- Remind the farmer if future prices are estimates, never guarantees.\n"
        "- If the question asks for something not in the data, clearly say that information is missing."
    )
    answer = _generate_text(prompt)
    return {
        "answer": answer,
        "language": language,
        "model": Config.GEMINI_MODEL,
        "grounded": True,
    }


def analyze_market_comparison(
    context_data: dict[str, Any],
    language: str = "en",
) -> dict[str, Any]:
    """Generate structured intelligent market analysis from Python-calculated comparisons."""
    prompt = (
        f"{_language_directive(language)}\n\n"
        "Verified market comparison results (calculated by Python):\n"
        f"{_build_context_block(context_data)}\n\n"
        "Return a valid JSON object with exactly these 4 string keys:\n"
        '1. "summary": Interpret the market differences and summarize the best available option.\n'
        '2. "recommendationReason": Explain why the highest-price market may not be the most profitable after transport, loading, and mandi fees.\n'
        '3. "expenseInsight": Explain transportation, loading, and storage expenses in simple words.\n'
        '4. "sellingConsiderations": Key selling considerations and risks (never guarantee future prices).\n'
        "Use ONLY numbers from the JSON above."
    )
    raw = _generate_text(prompt, response_mime_type="application/json")
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object")
    except ValueError:
        parsed = {
            "summary": raw,
            "recommendationReason": "",
            "expenseInsight": "",
            "sellingConsiderations": "",
        }

    return {
        "analysis": parsed,
        "language": language,
        "model": Config.GEMINI_MODEL,
    }


def explain_recommendation(
    context_data: dict[str, Any],
    language: str = "en",
) -> dict[str, Any]:
    """Generate a short personalized explanation of the Python-ranked recommendation."""
    prompt = (
        f"{_language_directive(language)}\n\n"
        "Verified farmer details, ranked markets, and Sell Now vs Wait decision:\n"
        f"{_build_context_block(context_data)}\n\n"
        "Write a short, personalized 3-4 sentence explanation for the farmer covering:\n"
        "- The #1 ranked market and why it leaves the most money in hand.\n"
        "- Whether selling now or waiting is recommended based on the supplied decision.\n"
        "- Any storage or spoilage risk to watch.\n"
        "Do not recalculate or override the Python ranking."
    )
    explanation = _generate_text(prompt)
    return {
        "explanation": explanation,
        "language": language,
        "model": Config.GEMINI_MODEL,
    }
