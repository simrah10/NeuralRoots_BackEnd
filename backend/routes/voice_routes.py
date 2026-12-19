"""Voice input route for multipart audio upload, Gemini audio understanding, and chat_history persistence."""

import json
from flask import Blueprint, request

from routes.ai_routes import _build_verified_context, save_chat_history
from services.gemini_service import GeminiServiceError
from services.voice_service import VoiceValidationError, process_voice_question
from utils.formatters import api_error, api_success
from utils.validators import VALID_LANGUAGES

voice_bp = Blueprint("voice", __name__)


@voice_bp.route("/api/assistant/voice", methods=["POST"])
def assistant_voice():
    if "audio" not in request.files:
        return api_error("No audio file uploaded. Please record your question and try again.", 400)

    audio_file = request.files["audio"]
    audio_bytes = audio_file.read()

    language = str(request.form.get("language") or "en").strip().lower()
    if language not in VALID_LANGUAGES:
        language = "en"

    context_payload: dict = {}
    raw_crop_input = request.form.get("cropInput")
    if raw_crop_input:
        try:
            context_payload["cropInput"] = json.loads(raw_crop_input)
        except ValueError:
            return api_error("Invalid cropInput JSON in form data.", 400)

    raw_context = request.form.get("context")
    if raw_context and "cropInput" not in context_payload:
        try:
            context_payload["context"] = json.loads(raw_context)
        except ValueError:
            return api_error("Invalid context JSON in form data.", 400)

    try:
        context_data = _build_verified_context(context_payload)
        result = process_voice_question(
            audio_bytes=audio_bytes,
            filename=audio_file.filename,
            mime_type=audio_file.mimetype,
            context_data=context_data,
            language=language,
        )
        crop_id = (context_payload.get("cropInput") or {}).get("cropId") if isinstance(context_payload.get("cropInput"), dict) else None
        chat_id = save_chat_history(
            question=result["transcript"],
            answer=result["answer"],
            language=language,
            is_voice=True,
            crop_id=crop_id,
        )
        result["chatId"] = chat_id
        return api_success(result)
    except VoiceValidationError as exc:
        return api_error(exc.message, exc.status_code)
    except GeminiServiceError as exc:
        return api_error(
            exc.message,
            exc.status_code,
            details={"code": exc.code, "fallbackAvailable": True, **exc.to_sanitized_details()},
        )
    except ValueError as exc:
        return api_error(str(exc), 400)
