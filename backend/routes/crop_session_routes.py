"""Conversational Gemini AI voice/text interview routes for Sell My Crop."""

from __future__ import annotations

from flask import Blueprint, request

from services.crop_session_service import (
    confirm_and_submit_crop_session,
    get_crop_session,
    get_repeat_prompt,
    send_crop_session_message,
    start_crop_session,
    update_crop_session_manual_fields,
)
from services.gemini_service import GeminiServiceError
from services.voice_service import VoiceValidationError
from utils.formatters import api_error, api_success

crop_session_bp = Blueprint("crop_session", __name__)


def _ai_error_response(exc: GeminiServiceError):
    details = {
        "code": exc.code,
        "fallbackAvailable": True,
        "manualFormAvailable": True,
        **exc.to_sanitized_details(),
    }
    return api_error(exc.message, exc.status_code, details=details)


@crop_session_bp.route("/api/assistant/crop-session/start", methods=["POST"])
def start_session():
    payload = request.get_json(silent=True) or {}
    language = str(payload.get("language") or "en")
    initial_form_data = payload.get("initialFormData") if isinstance(payload.get("initialFormData"), dict) else None

    try:
        session = start_crop_session(language=language, initial_form_data=initial_form_data)
        return api_success(session, message="Crop interview session started.", status=201)
    except GeminiServiceError as exc:
        return _ai_error_response(exc)
    except ValueError as exc:
        return api_error(str(exc), 400)


@crop_session_bp.route("/api/assistant/crop-session/message", methods=["POST"])
def send_message():
    is_multipart = bool(request.content_type and "multipart/form-data" in request.content_type.lower())

    if is_multipart:
        session_id = str(request.form.get("sessionId") or "").strip()
        language = request.form.get("language")
        user_text = request.form.get("message") or request.form.get("text")
        audio_file = request.files.get("audio")
        audio_bytes = audio_file.read() if audio_file else None
        audio_filename = audio_file.filename if audio_file else None
        audio_mime_type = audio_file.mimetype if audio_file else None
    else:
        payload = request.get_json(silent=True) or {}
        session_id = str(payload.get("sessionId") or "").strip()
        language = payload.get("language")
        user_text = payload.get("message") or payload.get("text")
        audio_bytes = None
        audio_filename = None
        audio_mime_type = None

    if not session_id:
        return api_error("sessionId is required.", 400)

    if user_text and len(str(user_text)) > 1500:
        return api_error("Message is too long (max 1500 characters).", 400)

    try:
        session = send_crop_session_message(
            session_id=session_id,
            user_text=str(user_text) if user_text is not None else None,
            language=str(language) if language else None,
            audio_bytes=audio_bytes,
            audio_filename=audio_filename,
            audio_mime_type=audio_mime_type,
        )
        return api_success(session)
    except VoiceValidationError as exc:
        return api_error(exc.message, exc.status_code, details={"manualFormAvailable": True})
    except GeminiServiceError as exc:
        return _ai_error_response(exc)
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)


@crop_session_bp.route("/api/assistant/crop-session/<session_id>", methods=["GET"])
def get_session(session_id: str):
    try:
        session = get_crop_session(session_id)
    except ValueError as exc:
        return api_error(str(exc), 400)
    if not session:
        return api_error("Crop interview session not found.", 404)
    return api_success(session)


@crop_session_bp.route("/api/assistant/crop-session/<session_id>", methods=["PATCH"])
def patch_session_fields(session_id: str):
    payload = request.get_json(silent=True) or {}
    updates = payload.get("fields") if isinstance(payload.get("fields"), dict) else {
        k: v for k, v in payload.items() if k != "clearFields"
    }
    clear_fields = payload.get("clearFields") if isinstance(payload.get("clearFields"), list) else None

    try:
        session = update_crop_session_manual_fields(
            session_id=session_id,
            manual_updates=updates,
            clear_fields=clear_fields,
        )
        return api_success(session, message="Form edits synced with AI session.")
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)


@crop_session_bp.route("/api/assistant/crop-session/<session_id>/repeat", methods=["POST"])
def repeat_last_question(session_id: str):
    try:
        result = get_repeat_prompt(session_id)
    except ValueError as exc:
        return api_error(str(exc), 400)
    if not result:
        return api_error("Crop interview session not found.", 404)
    return api_success(result)


@crop_session_bp.route("/api/assistant/crop-session/<session_id>/confirm", methods=["POST"])
def confirm_session(session_id: str):
    payload = request.get_json(silent=True) or {}
    confirmed = bool(payload.get("confirmed", False))
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
    language = payload.get("language")
    sort_by = str(payload.get("sortBy") or payload.get("preferredSort") or "netProceeds")

    try:
        result = confirm_and_submit_crop_session(
            session_id=session_id,
            confirmed=confirmed,
            overrides=overrides,
            language=str(language) if language else None,
            sort_by=sort_by,
        )
    except LookupError as exc:
        return api_error(str(exc), 404)
    except ValueError as exc:
        return api_error(str(exc), 400)

    if result.get("alreadySubmitted"):
        return api_error(
            "This crop interview session has already been submitted.",
            409,
            details={
                "code": "already_submitted",
                "submissionId": result.get("submissionId"),
                "comparisonId": result.get("comparisonId"),
            },
        )

    if not result["submitted"]:
        return api_error(
            "Some required details must be completed or confirmed before market comparison.",
            400,
            details={
                "validationErrors": result["validationErrors"],
                "missingForSubmission": result["submission"]["missingForSubmission"],
                "submission": result["submission"],
            },
        )

    return api_success(result, message="Crop details confirmed and markets compared.", status=201)
