"""Google Gemini AI integration using the official google-genai Python SDK."""

import json
import logging
import math
import re
import socket
import time
from typing import Any, Callable, Optional, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from config import Config

_timeout_error_types: list[type[BaseException]] = [TimeoutError, socket.timeout]
for _http_mod_name in ("httpx", "httpx2"):
    try:
        _http_mod = __import__(_http_mod_name)
        _timeout_cls = getattr(_http_mod, "TimeoutException", None)
        if isinstance(_timeout_cls, type) and issubclass(_timeout_cls, BaseException):
            _timeout_error_types.append(_timeout_cls)
    except ImportError:
        pass
_TIMEOUT_ERRORS: tuple[type[BaseException], ...] = tuple(_timeout_error_types)

_T = TypeVar("_T")
_MIN_RETRY_WINDOW_SECONDS = 5.0
_MAX_RETRY_BACKOFF_SECONDS = 2.0

logger = logging.getLogger(__name__)

NEURALROOTS_SYSTEM_INSTRUCTION = (
    "You are NeuralRoots, a helpful agricultural market-selling assistant. "
    "Understand farmers' questions and respond in simple, practical language. "
    "Help farmers compare markets, understand selling expenses and make informed selling decisions. "
    "Never invent market prices or guarantee profits. "
    "Follow strict price source priority: (1) Real AGMARKNET market prices, (2) Actual MongoDB market prices, "
    "(3) Clearly labelled DEMO fallback estimates. Whenever referencing a DEMO price, explicitly state it is an "
    "illustrative demo estimate, not a verified live mandi price. "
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

    def __init__(
        self,
        message: str,
        code: str = "ai_unavailable",
        status_code: int = 503,
        *,
        upstream_status: Optional[int] = None,
        upstream_error_status: Optional[str] = None,
        upstream_reason: Optional[str] = None,
        upstream_message: Optional[str] = None,
        field_violations: Optional[list[dict[str, str]]] = None,
        retryable: Optional[bool] = None,
        attempts_made: Optional[int] = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.upstream_status = upstream_status
        self.upstream_error_status = upstream_error_status
        self.upstream_reason = upstream_reason
        self.upstream_message = upstream_message
        self.field_violations = field_violations or []
        self.retryable = retryable
        self.attempts_made = attempts_made

    def to_sanitized_details(self) -> dict[str, Any]:
        """Return safe, non-sensitive upstream metadata for API error responses."""
        details: dict[str, Any] = {}
        if self.upstream_status is not None:
            details["upstreamStatus"] = self.upstream_status
        if self.upstream_error_status:
            details["upstreamErrorStatus"] = self.upstream_error_status
        if self.upstream_reason:
            details["upstreamReason"] = self.upstream_reason
        if self.upstream_message:
            details["upstreamMessage"] = self.upstream_message
        if self.field_violations:
            details["fieldViolations"] = self.field_violations
        if self.retryable is not None:
            details["retryable"] = self.retryable
        if self.attempts_made is not None:
            details["attemptsMade"] = self.attempts_made
        return details


_API_KEY_INVALID_REASONS = frozenset({
    "API_KEY_INVALID",
    "API_KEY_EXPIRED",
    "API_KEY_REVOKED",
    "API_KEY_NOT_FOUND",
})
_API_KEY_RESTRICTED_REASONS = frozenset({
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IP_ADDRESS_BLOCKED",
    "API_KEY_ANDROID_APP_BLOCKED",
    "API_KEY_IOS_APP_BLOCKED",
    "API_KEY_SERVICE_BLOCKED",
    "SERVICE_DISABLED",
})


def _sanitize_upstream_text(raw: Any, max_len: int = 360) -> str:
    """Redact API keys, tokens, and query secrets before logging or returning text."""
    text = str(raw or "").strip()
    if not text:
        return ""
    configured_key = Config.GEMINI_API_KEY
    if configured_key and len(configured_key) >= 6:
        text = text.replace(configured_key, "[REDACTED]")
    text = re.sub(r"AIza[0-9A-Za-z_-]{10,}", "[REDACTED_KEY]", text)
    text = re.sub(r"AQ\.[0-9A-Za-z._-]{10,}", "[REDACTED_KEY]", text)
    text = re.sub(r"([?&]key=)[^&\s\"']+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"(Bearer\s+)[^\s\"']+", r"\1[REDACTED]", text, flags=re.IGNORECASE)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text


def _extract_google_api_error_info(exc: genai_errors.APIError) -> dict[str, Any]:
    """Extract structured HTTP status, RPC status, ErrorInfo reason, message, and field violations."""
    raw_code = getattr(exc, "code", None)
    try:
        http_status = int(raw_code) if raw_code is not None else 502
    except (TypeError, ValueError):
        http_status = 502

    raw_status = getattr(exc, "status", None)
    google_status = _sanitize_upstream_text(raw_status, max_len=80) if raw_status else None

    raw_message = getattr(exc, "message", None) or str(exc)
    google_message = _sanitize_upstream_text(raw_message)

    details_payload = getattr(exc, "details", None)
    error_obj = details_payload.get("error", {}) if isinstance(details_payload, dict) else {}
    if not isinstance(error_obj, dict):
        error_obj = {}

    if not google_status and error_obj.get("status"):
        google_status = _sanitize_upstream_text(error_obj["status"], max_len=80)
    if error_obj.get("message"):
        google_message = _sanitize_upstream_text(error_obj["message"])

    error_reason: Optional[str] = None
    field_violations: list[dict[str, str]] = []
    rpc_details = error_obj.get("details")
    if isinstance(rpc_details, list):
        for item in rpc_details:
            if not isinstance(item, dict):
                continue
            item_type = str(item.get("@type") or "")
            if "ErrorInfo" in item_type and not error_reason and item.get("reason"):
                error_reason = _sanitize_upstream_text(item["reason"], max_len=100)
            if "BadRequest" in item_type and isinstance(item.get("fieldViolations"), list):
                for violation in item["fieldViolations"][:10]:
                    if not isinstance(violation, dict):
                        continue
                    field_violations.append({
                        "field": _sanitize_upstream_text(violation.get("field", ""), max_len=120),
                        "description": _sanitize_upstream_text(violation.get("description", ""), max_len=240),
                    })

    return {
        "http_status": http_status,
        "google_status": google_status,
        "reason": error_reason,
        "message": google_message,
        "field_violations": field_violations,
    }


def _is_transient_retryable_api_error(info: dict[str, Any]) -> bool:
    """Return True strictly for transient upstream 503/504 availability or deadline errors."""
    http_status = info["http_status"]
    google_status = (info.get("google_status") or "").upper()
    return http_status in (503, 504) or google_status in ("UNAVAILABLE", "DEADLINE_EXCEEDED")


def map_gemini_api_error(
    exc: genai_errors.APIError,
    operation: str = "generate_content",
    manual_fallback_hint: str = "",
    attempts_made: int = 1,
) -> GeminiServiceError:
    """Log the sanitized original Google API error and map it accurately without misreporting 400s."""
    info = _extract_google_api_error_info(exc)
    http_status = info["http_status"]
    google_status = info["google_status"] or ""
    reason = info["reason"] or ""
    message = info["message"] or ""
    field_violations = info["field_violations"]
    msg_lower = message.lower()

    logger.error(
        "Google Gemini APIError | op=%s | model=%s | http_status=%s | google_status=%s | reason=%s | attempts=%s | message=%s | field_violations=%s",
        operation,
        Config.GEMINI_MODEL,
        http_status,
        google_status or "UNKNOWN",
        reason or "NONE",
        attempts_made,
        message or "(no message)",
        json.dumps(field_violations, ensure_ascii=False) if field_violations else "[]",
    )

    suffix = f" {manual_fallback_hint.strip()}" if manual_fallback_hint.strip() else ""
    common_kwargs: dict[str, Any] = {
        "upstream_status": http_status,
        "upstream_error_status": google_status or None,
        "upstream_reason": reason or None,
        "upstream_message": message or None,
        "field_violations": field_violations,
        "attempts_made": attempts_made,
    }

    if (
        http_status == 429
        or google_status == "RESOURCE_EXHAUSTED"
        or reason in ("RATE_LIMIT_EXCEEDED", "QUOTA_EXCEEDED")
    ):
        return GeminiServiceError(
            f"Gemini API quota or rate limit reached.{suffix}",
            code="quota_exceeded",
            status_code=429,
            retryable=True,
            **common_kwargs,
        )

    if reason in _API_KEY_INVALID_REASONS or http_status == 401 or re.search(
        r"\bapi[_\s-]?key\b.*(?:not valid|invalid|expired|revoked)", msg_lower
    ):
        return GeminiServiceError(
            f"Gemini API key is invalid, expired, or revoked.{suffix}",
            code="invalid_api_key",
            status_code=503,
            retryable=False,
            **common_kwargs,
        )

    if reason in _API_KEY_RESTRICTED_REASONS or http_status == 403 or google_status == "PERMISSION_DENIED":
        return GeminiServiceError(
            f"Gemini API access is restricted or unauthorized for this backend.{suffix}",
            code="api_key_restricted",
            status_code=503,
            retryable=False,
            **common_kwargs,
        )

    if http_status == 404 or google_status == "NOT_FOUND":
        return GeminiServiceError(
            f"Configured Gemini model '{Config.GEMINI_MODEL}' was not found on the API endpoint.{suffix}",
            code="model_not_found",
            status_code=502,
            retryable=False,
            **common_kwargs,
        )

    if http_status == 400 or google_status == "INVALID_ARGUMENT":
        return GeminiServiceError(
            f"Gemini rejected the request payload (HTTP 400).{suffix}",
            code="invalid_request",
            status_code=502,
            retryable=False,
            **common_kwargs,
        )

    if http_status == 504 or google_status == "DEADLINE_EXCEEDED":
        hint = suffix or " Your entered information is safe — please retry in a moment or continue manually."
        return GeminiServiceError(
            f"Gemini AI request timed out before completing (HTTP 504).{hint}",
            code="timeout",
            status_code=504,
            retryable=True,
            **common_kwargs,
        )

    if http_status == 503 or google_status == "UNAVAILABLE":
        hint = suffix or " Your entered information is safe — please retry shortly or continue manually."
        return GeminiServiceError(
            f"Gemini AI service is temporarily unavailable (HTTP 503).{hint}",
            code="service_unavailable",
            status_code=503,
            retryable=True,
            **common_kwargs,
        )

    return GeminiServiceError(
        f"Unable to complete Gemini AI request right now.{suffix}",
        code="api_error",
        status_code=502,
        retryable=False,
        **common_kwargs,
    )


def retry_transient_gemini_call(
    call_fn: Callable[[int], _T],
    operation: str = "generate_content",
    manual_fallback_hint: str = "",
) -> _T:
    """Execute a read-only Gemini inference call with at most ONE controlled retry for transient 503/504 errors.

    Enforces a strict total wall-clock budget across Attempt 1 + backoff + Attempt 2 by passing
    the capped per-attempt timeout (in milliseconds) to ``call_fn`` so a retry can never exceed
    the configured retry budget (28s default, safely under the frontend's 30s timeout and Gunicorn's 60s timeout).
    """
    started = time.monotonic()
    backoff = min(_MAX_RETRY_BACKOFF_SECONDS, max(0.0, float(Config.GEMINI_RETRY_BACKOFF_SECONDS)))
    budget = max(_MIN_RETRY_WINDOW_SECONDS, float(Config.GEMINI_RETRY_BUDGET_SECONDS))
    configured_timeout_ms = max(5, int(Config.GEMINI_TIMEOUT_SECONDS or 25)) * 1000
    next_timeout_ms = min(configured_timeout_ms, max(1000, math.floor(budget) * 1000))

    for attempt in (1, 2):
        try:
            return call_fn(next_timeout_ms)
        except genai_errors.APIError as exc:
            info = _extract_google_api_error_info(exc)
            elapsed = time.monotonic() - started
            remaining_after_backoff = budget - elapsed - backoff
            if (
                attempt == 1
                and _is_transient_retryable_api_error(info)
                and remaining_after_backoff >= _MIN_RETRY_WINDOW_SECONDS
            ):
                # Floor to whole seconds so SDK's X-Server-Timeout ceil() never exceeds remaining budget
                next_timeout_ms = min(configured_timeout_ms, math.floor(remaining_after_backoff) * 1000)
                logger.warning(
                    "Transient Google Gemini error | op=%s | model=%s | http_status=%s | google_status=%s | elapsed_s=%.2f | retrying_once_after_s=%.2f | retry_timeout_ms=%s",
                    operation,
                    Config.GEMINI_MODEL,
                    info["http_status"],
                    info["google_status"] or "UNKNOWN",
                    elapsed,
                    backoff,
                    next_timeout_ms,
                )
                if backoff > 0:
                    time.sleep(backoff)
                continue

            if attempt == 1 and _is_transient_retryable_api_error(info):
                logger.warning(
                    "Skipping Gemini retry due to time budget | op=%s | model=%s | http_status=%s | elapsed_s=%.2f | budget_s=%.2f",
                    operation,
                    Config.GEMINI_MODEL,
                    info["http_status"],
                    elapsed,
                    budget,
                )
            raise map_gemini_api_error(
                exc,
                operation=operation,
                manual_fallback_hint=manual_fallback_hint,
                attempts_made=attempt,
            ) from exc
        except _TIMEOUT_ERRORS as exc:
            logger.error(
                "Google Gemini client timeout | op=%s | model=%s | attempts=%s | elapsed_s=%.2f | attempt_timeout_ms=%s",
                operation,
                Config.GEMINI_MODEL,
                attempt,
                time.monotonic() - started,
                next_timeout_ms,
            )
            hint = f" {manual_fallback_hint.strip()}" if manual_fallback_hint.strip() else " Your entered information is safe — please retry in a moment or continue manually."
            raise GeminiServiceError(
                f"Gemini AI request timed out.{hint}",
                code="timeout",
                status_code=504,
                retryable=True,
                attempts_made=attempt,
            ) from exc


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
    timeout_ms = max(5, int(Config.GEMINI_TIMEOUT_SECONDS or 25)) * 1000
    return genai.Client(
        api_key=Config.GEMINI_API_KEY,
        http_options=types.HttpOptions(timeout=timeout_ms),
    )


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
        response = retry_transient_gemini_call(
            lambda timeout_ms: client.models.generate_content(
                model=Config.GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    **config_kwargs,
                    http_options=types.HttpOptions(timeout=timeout_ms),
                ),
            ),
            operation="generate_text",
        )
    except GeminiServiceError:
        raise
    except Exception as exc:
        logger.exception("Unexpected Gemini error")
        raise GeminiServiceError(
            "AI assistant is temporarily unavailable. Market calculations still work normally.",
            code="network_or_unknown",
            status_code=503,
            retryable=True,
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
    history: Optional[list[dict[str, str]]] = None,
) -> dict[str, Any]:
    """Answer a farmer's typed question grounded strictly in calculated market data."""
    history_block = ""
    if history:
        trimmed = [
            {"role": str(m.get("role", "user")), "text": str(m.get("text", ""))[:500]}
            for m in history[-10:]
            if isinstance(m, dict) and str(m.get("text", "")).strip()
        ]
        if trimmed:
            history_block = (
                "Recent conversation context:\n"
                f"{json.dumps(trimmed, ensure_ascii=False, indent=2)}\n\n"
            )
    prompt = (
        f"{_language_directive(language)}\n\n"
        "Verified NeuralRoots application data (AGMARKNET/MongoDB real rates or clearly marked DEMO fallback estimates, plus Python-calculated numbers):\n"
        f"{_build_context_block(context_data)}\n\n"
        f"{history_block}"
        f"Farmer's question: {question}\n\n"
        "Instructions:\n"
        "- Answer clearly in 3-5 short sentences or bullet points.\n"
        "- Only use prices, expenses, distances, and net proceeds from the verified data above.\n"
        "- If a price is marked DEMO / isDemoFallback=true, explicitly label it as an illustrative demo estimate, never a live mandi price.\n"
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
        parsed = _parse_json_object(raw)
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


def _clean_speech_text(text: str) -> str:
    """Strip markdown formatting so browser TTS speaks naturally."""
    cleaned = re.sub(r"[*_`#>]+", "", text or "")
    cleaned = re.sub(r"^\s*[-•]\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    """Parse JSON object from Gemini response, tolerating accidental markdown fences."""
    cleaned = str(raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from Gemini.")
    return parsed


def _generate_json_contents(
    contents: Any,
    system_instruction: str,
    temperature: float = 0.2,
    operation: str = "generate_json",
) -> dict[str, Any]:
    """Call Gemini expecting a JSON object response; never falls back to fake text."""
    client = _get_client()
    try:
        response = retry_transient_gemini_call(
            lambda timeout_ms: client.models.generate_content(
                model=Config.GEMINI_MODEL,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    response_mime_type="application/json",
                    temperature=temperature,
                    http_options=types.HttpOptions(timeout=timeout_ms),
                ),
            ),
            operation=operation,
            manual_fallback_hint="Your entered information is safe — please retry or continue filling the form manually.",
        )
    except GeminiServiceError:
        raise
    except Exception as exc:
        logger.exception("Unexpected Gemini interview error")
        raise GeminiServiceError(
            "AI assistant is temporarily unavailable. You can continue filling the form manually.",
            code="network_or_unknown",
            status_code=503,
            retryable=True,
        ) from exc

    raw = getattr(response, "text", None)
    if not raw or not str(raw).strip():
        raise GeminiServiceError(
            "Gemini returned an empty response. Please try again.",
            code="invalid_response",
            status_code=502,
        )

    try:
        return _parse_json_object(str(raw))
    except ValueError as exc:
        logger.warning("Gemini returned non-JSON payload for crop interview turn.")
        raise GeminiServiceError(
            "Gemini returned an unexpected format. Please try repeating your answer.",
            code="invalid_response",
            status_code=502,
        ) from exc


INTERVIEW_SYSTEM_INSTRUCTION = (
    "You are NeuralRoots, a warm, patient agricultural assistant interviewing a farmer step by step "
    "to collect crop-selling details inside the 'Sell My Crop' form. "
    "Rules: "
    "1. Ask ONLY ONE question at a time. Never bundle two unrelated questions together. "
    "2. Understand English, Hindi, Telugu, and mixed-language (Hinglish/Tenglish) answers naturally. "
    "3. Extract ONLY facts explicitly stated by the farmer—NEVER invent or guess missing values, units, dates, grades, or prices. "
    "4. Never invent live market prices. Only mention a market price if supplied in Verified Market Price Context; if marked DEMO, clearly describe it as an illustrative demo estimate, never a live mandi price or guaranteed selling price. "
    "5. Never re-ask a field that is already filled unless the farmer wants to change it or the value is unclear/invalid. "
    "6. When all required fields are filled and optional fields are either answered or skipped, summarize every collected detail clearly (and mention the grounded market price reference if provided, clearly flagging DEMO vs REAL) and ask: "
    "'Are these details correct? Shall I proceed with market comparison?' (localized naturally to the requested language). "
    "7. Keep replies short (1-3 simple sentences) and farmer-friendly, suitable for speaking aloud via text-to-speech."
)


def generate_interview_start(
    language: str,
    interview_steps: list[dict[str, Any]],
    collected_fields: dict[str, Any],
    next_step: Optional[dict[str, Any]],
    crop_catalog: list[dict[str, str]],
    today_iso: str,
) -> dict[str, Any]:
    """Call Gemini to greet the farmer and ask the very first missing interview question."""
    lang_label = LANGUAGE_LABELS.get(language, "English")
    prompt = (
        f"Language to reply in: {lang_label} (code: {language}).\n"
        f"Today's date (IST): {today_iso}.\n\n"
        "9-step interview order:\n"
        f"{json.dumps(interview_steps, ensure_ascii=False, indent=2)}\n\n"
        "Already collected fields (do NOT re-ask these):\n"
        f"{json.dumps(collected_fields, ensure_ascii=False, indent=2)}\n\n"
        "First missing step to ask now:\n"
        f"{json.dumps(next_step, ensure_ascii=False, indent=2)}\n\n"
        "Supported crop catalog preview (for awareness only; do not list all of them):\n"
        f"{json.dumps(crop_catalog[:30], ensure_ascii=False)}\n\n"
        "Return a valid JSON object with exactly these keys:\n"
        '- "reply": A warm 1-2 sentence greeting introducing NeuralRoots AI Assistant followed by ONLY the single question for the first missing step (or, if nothing is missing, a brief summary asking for confirmation).\n'
        '- "speechText": Same message rewritten cleanly for spoken text-to-speech (no markdown, bullets, or emojis).\n'
        '- "askedStep": Step id being asked (e.g. "crop", "quantity", ..., or "confirm").'
    )
    parsed = _generate_json_contents(
        prompt,
        INTERVIEW_SYSTEM_INSTRUCTION,
        temperature=0.3,
        operation="crop_session_start",
    )
    reply = str(parsed.get("reply") or "").strip()
    if not reply:
        raise GeminiServiceError(
            "Gemini returned an empty greeting. Please retry or use the manual form.",
            code="invalid_response",
            status_code=502,
        )
    speech_text = _clean_speech_text(str(parsed.get("speechText") or reply))
    asked_step = str(parsed.get("askedStep") or (next_step["id"] if next_step else "confirm")).strip()
    return {
        "reply": reply,
        "speechText": speech_text,
        "askedStep": asked_step,
        "model": Config.GEMINI_MODEL,
    }


def generate_interview_turn(
    language: str,
    status: str,
    interview_steps: list[dict[str, Any]],
    collected_fields: dict[str, Any],
    manual_fields: list[str],
    skipped_optional_fields: list[str],
    missing_required_fields: list[str],
    missing_optional_fields: list[str],
    conversation_history: list[dict[str, Any]],
    crop_catalog: list[dict[str, str]],
    suggested_markets: list[str],
    today_iso: str,
    user_text: Optional[str] = None,
    audio_bytes: Optional[bytes] = None,
    audio_mime_type: Optional[str] = None,
    validation_feedback: Optional[list[str]] = None,
    market_price_preview: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Process one farmer text or voice turn with Gemini and return structured extraction + next question."""
    lang_label = LANGUAGE_LABELS.get(language, "English")
    has_audio = bool(audio_bytes and audio_mime_type)

    instructions = (
        f"Language to reply in: {lang_label} (code: {language}).\n"
        f"Current session status: {status}.\n"
        f"Today's date (IST): {today_iso}.\n\n"
        "9-step interview schema (in exact order):\n"
        f"{json.dumps(interview_steps, ensure_ascii=False, indent=2)}\n\n"
        "Currently collected fields:\n"
        f"{json.dumps(collected_fields, ensure_ascii=False, indent=2)}\n\n"
        f"Fields edited manually by the farmer (preserve unless farmer explicitly corrects them now): {json.dumps(manual_fields)}\n"
        f"Optional fields already skipped: {json.dumps(skipped_optional_fields)}\n"
        f"Currently missing required steps: {json.dumps(missing_required_fields)}\n"
        f"Currently missing optional steps: {json.dumps(missing_optional_fields)}\n"
        f"Known AGMARKNET market names near selected location (optional hints only, never invent prices): {json.dumps(suggested_markets, ensure_ascii=False)}\n"
        "Valid crop catalog (map regional names like వరి/धान/పత్తి/कपास/టమాట/टमाटर/ఉల్లి/प्याज/గోధుమ/गेहूं to matching cropId):\n"
        f"{json.dumps(crop_catalog, ensure_ascii=False)}\n\n"
        "Recent conversation history:\n"
        f"{json.dumps(conversation_history[-16:], ensure_ascii=False, indent=2)}\n\n"
    )
    if validation_feedback:
        instructions += f"Validation notes from previous turn: {json.dumps(validation_feedback, ensure_ascii=False)}\n\n"
    if market_price_preview:
        instructions += (
            "Verified Market Price Context (from NeuralRoots market_price_service; cite ONLY when summarizing, never invent prices, and always label DEMO prices as illustrative demo estimates):\n"
            f"{json.dumps(market_price_preview, ensure_ascii=False, indent=2)}\n\n"
        )

    if has_audio:
        instructions += (
            "The farmer answered by voice in the attached audio (may be Telugu, Hindi, English, or mixed language). "
            "First transcribe accurately into 'transcript'. If audio is silent/unintelligible, set needsClarification=true and politely ask the farmer to repeat.\n\n"
        )
    else:
        instructions += f"Farmer's latest message:\n{json.dumps(user_text or '', ensure_ascii=False)}\n\n"

    instructions += (
        "Return a valid JSON object with EXACTLY these keys:\n"
        '- "transcript": Accurate transcription of the farmer\'s latest answer (same as user message if text input).\n'
        '- "detectedLanguage": Detected language code ("en", "hi", "te", "mixed", or other ISO code).\n'
        '- "extractedFields": Object containing ONLY fields explicitly stated or corrected in the latest message. Omit or set null for anything not stated:\n'
        '    - "cropName": string (crop name as stated/normalized)\n'
        '    - "cropId": string (exact id from crop catalog when confidently matched, else null)\n'
        '    - "quantity": number (positive numeric amount only, e.g. 20)\n'
        '    - "unit": "kg" or "quintals" ONLY if explicitly stated (do NOT guess unit! If farmer says "tonnes"/"tons", put "tonnes" in originalUnit and unit="quintals" with quantity multiplied by 10)\n'
        '    - "originalUnit": string or null (original unit spoken by farmer if mentioned, e.g. "tonnes", "bags", "sacks")\n'
        '    - "state": string (Indian state name)\n'
        '    - "district": string (district name)\n'
        '    - "market": string (optional mandi/market name if given)\n'
        '    - "harvestStatus": "harvested" or "still_growing"\n'
        '    - "harvestDate": "YYYY-MM-DD" ONLY if farmer stated an explicit date or clear relative day (e.g. "today", "yesterday", "2 days ago") using Today\'s date above; otherwise null\n'
        '    - "sellTimeline": short phrase describing when they plan to sell (e.g. "immediately", "within 7 days", "in 2 weeks")\n'
        '    - "maxWaitDays": integer 0-90 ONLY if reasonably clear from their answer (e.g. today=0, tomorrow=1, 1 week=7, 10 days=10, 2 weeks=14, 1 month=30); otherwise null\n'
        '    - "storageAvailability": "proper" (cold storage/warehouse/ventilated godown), "basic" (home room/shed), or "none" (no storage/open air)\n'
        '    - "variety": string (optional variety like BPT, Sona Masuri, Desi, Gulabi)\n'
        '    - "gradeLabel": string (optional grade label like FAQ, Local, Grade A)\n'
        '    - "qualityGrade": "A", "B", or "C" ONLY if clearly stated (A=premium/fine/Grade A, B=standard/FAQ/good, C=fair/mixed/low/local)\n'
        '- "correctionFields": array of field names explicitly changed/corrected from earlier answers (e.g. ["quantity"]).\n'
        '- "skippedOptionalFields": array containing "market" and/or "varietyOrGrade" ONLY if the farmer explicitly says skip/no preference/don\'t know for that optional field.\n'
        '- "needsClarification": boolean (true if the answer is unclear, contradictory, incomplete such as quantity without unit, or unrecognized).\n'
        '- "clarificationField": string or null (step id needing clarification).\n'
        '- "confirmationIntent": "none" | "confirm" | "edit" | "cancel". Set "confirm" ONLY when status is "confirming" (or all required+optional steps are complete) AND the farmer explicitly approves proceeding with market comparison.\n'
        '- "reply": Short, warm acknowledgement + ONLY ONE question for the FIRST still-missing field (remember to include fields extracted right now so you NEVER re-ask them!). If NO required or optional fields remain missing, summarize all collected details cleanly (explicitly noting skipped/missing ones) and end with the localized equivalent of: "Are these details correct? Shall I proceed with market comparison?".\n'
        '- "speechText": Plain spoken version of "reply" suitable for TTS (no markdown, bullets, asterisks, or emojis).\n'
        '- "askedStep": step id asked next ("crop", "quantity", "state", "district", "market", "harvestStatus", "sellTimeline", "storageAvailability", "varietyOrGrade", "confirm", or "clarification").'
    )

    contents: Any = (
        [types.Part.from_bytes(data=audio_bytes, mime_type=audio_mime_type), instructions]
        if has_audio
        else instructions
    )
    parsed = _generate_json_contents(
        contents,
        INTERVIEW_SYSTEM_INSTRUCTION,
        temperature=0.2,
        operation="crop_session_message",
    )
    reply = str(parsed.get("reply") or "").strip()
    if not reply:
        raise GeminiServiceError(
            "Gemini returned an empty reply. Please repeat your answer.",
            code="invalid_response",
            status_code=502,
        )

    extracted = parsed.get("extractedFields")
    if not isinstance(extracted, dict):
        extracted = {}
    corrections = parsed.get("correctionFields")
    if not isinstance(corrections, list):
        corrections = []
    skipped = parsed.get("skippedOptionalFields")
    if not isinstance(skipped, list):
        skipped = []

    confirm_intent = str(parsed.get("confirmationIntent") or "none").strip().lower()
    if confirm_intent not in ("none", "confirm", "edit", "cancel"):
        confirm_intent = "none"

    return {
        "transcript": str(parsed.get("transcript") or user_text or "").strip(),
        "detectedLanguage": str(parsed.get("detectedLanguage") or language).strip().lower(),
        "extractedFields": extracted,
        "correctionFields": [str(f) for f in corrections if isinstance(f, str)],
        "skippedOptionalFields": [str(f) for f in skipped if isinstance(f, str)],
        "needsClarification": bool(parsed.get("needsClarification", False)),
        "clarificationField": str(parsed.get("clarificationField") or "").strip() or None,
        "confirmationIntent": confirm_intent,
        "reply": reply,
        "speechText": _clean_speech_text(str(parsed.get("speechText") or reply)),
        "askedStep": str(parsed.get("askedStep") or "").strip() or None,
        "model": Config.GEMINI_MODEL,
    }
