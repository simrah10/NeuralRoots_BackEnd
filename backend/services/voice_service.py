"""Voice input processing using Google Gemini audio understanding."""

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from google.genai import errors as genai_errors
from google.genai import types

from config import Config
from services.gemini_service import (
    LANGUAGE_LABELS,
    NEURALROOTS_SYSTEM_INSTRUCTION,
    GeminiServiceError,
    _TIMEOUT_ERRORS,
    _get_client,
    _parse_json_object,
)
from utils.validators import (
    ALLOWED_AUDIO_EXTENSIONS,
    ALLOWED_AUDIO_MIME_TYPES,
    normalize_mime_type,
)

logger = logging.getLogger(__name__)


class VoiceValidationError(Exception):
    """Raised when uploaded audio fails MIME, extension, or size validation."""

    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def validate_audio_upload(filename: str | None, mime_type: str | None, size_bytes: int) -> str:
    """Validate audio file size, MIME type, and extension. Returns normalized MIME type."""
    max_bytes = int(Config.MAX_AUDIO_SIZE_MB * 1024 * 1024)
    if size_bytes <= 0:
        raise VoiceValidationError("Audio recording is empty. Please record your question and try again.")
    if size_bytes > max_bytes:
        raise VoiceValidationError(
            f"Audio file is too large (max {Config.MAX_AUDIO_SIZE_MB:g} MB).",
            status_code=413,
        )

    norm_mime = normalize_mime_type(mime_type)
    ext = Path(filename or "").suffix.lower()

    if norm_mime and norm_mime not in ALLOWED_AUDIO_MIME_TYPES:
        # Some browsers send application/octet-stream with a valid extension
        if not (norm_mime == "application/octet-stream" and ext in ALLOWED_AUDIO_EXTENSIONS):
            raise VoiceValidationError(
                f"Unsupported audio format '{norm_mime}'. Supported formats: webm, ogg, wav, mp3, m4a, mp4."
            )
    elif not norm_mime and ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise VoiceValidationError("Missing or unsupported audio format.")

    if not norm_mime or norm_mime == "application/octet-stream":
        ext_to_mime = {
            ".webm": "audio/webm",
            ".ogg": "audio/ogg",
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".mp4": "audio/mp4",
            ".aac": "audio/aac",
            ".flac": "audio/flac",
        }
        norm_mime = ext_to_mime.get(ext, "audio/webm")

    return norm_mime


def process_voice_question(
    audio_bytes: bytes,
    filename: str | None,
    mime_type: str | None,
    context_data: dict[str, Any],
    language: str = "en",
) -> dict[str, Any]:
    """Process a farmer's voice recording via a temporary file, send to Gemini, and delete the file."""
    norm_mime = validate_audio_upload(filename, mime_type, len(audio_bytes))

    temp_path: str | None = None
    try:
        ext = Path(filename or "").suffix.lower() or ".webm"
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            tmp.write(audio_bytes)
            temp_path = tmp.name

        # Read back from temp file to ensure clean, isolated handling
        with open(temp_path, "rb") as f:
            payload_bytes = f.read()

        client = _get_client()
        lang_label = LANGUAGE_LABELS.get(language, "English")

        prompt = (
            f"Listen carefully to the farmer's spoken question (which may be in English, Hindi, Telugu, or another Indian language).\n"
            f"Verified NeuralRoots application data:\n{json.dumps(context_data, ensure_ascii=False, indent=2)}\n\n"
            "Return a valid JSON object with exactly two string keys:\n"
            '1. "transcript": Accurate transcription of what the farmer asked.\n'
            f'2. "answer": A clear, simple, practical answer in {lang_label} grounded ONLY in the verified data above. '
            "If the audio is unclear or silent, ask the farmer politely to repeat their question."
        )

        response = client.models.generate_content(
            model=Config.GEMINI_MODEL,
            contents=[
                types.Part.from_bytes(data=payload_bytes, mime_type=norm_mime),
                prompt,
            ],
            config=types.GenerateContentConfig(
                system_instruction=NEURALROOTS_SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                temperature=0.3,
            ),
        )

        raw = getattr(response, "text", None)
        if not raw or not str(raw).strip():
            raise GeminiServiceError(
                "Could not process voice recording. Please try speaking again.",
                code="invalid_response",
                status_code=502,
            )

        try:
            parsed = _parse_json_object(str(raw))
            transcript = str(parsed.get("transcript") or "").strip()
            answer = str(parsed.get("answer") or "").strip()
        except ValueError:
            transcript = "(Voice question)"
            answer = str(raw).strip()

        if not answer:
            raise GeminiServiceError(
                "Voice response was empty. Please try again.",
                code="invalid_response",
                status_code=502,
            )

        return {
            "transcript": transcript or "(Voice question)",
            "answer": answer,
            "language": language,
            "mimeType": norm_mime,
            "model": Config.GEMINI_MODEL,
        }

    except (VoiceValidationError, GeminiServiceError):
        raise
    except _TIMEOUT_ERRORS as exc:
        raise GeminiServiceError(
            "Gemini voice processing timed out. Please try again or type your question.",
            code="timeout",
            status_code=504,
        ) from exc
    except genai_errors.APIError as exc:
        status = getattr(exc, "code", 502) or 502
        msg_lower = str(exc).lower()
        if status == 429 or "quota" in msg_lower or "rate" in msg_lower:
            raise GeminiServiceError(
                "Gemini API quota reached. Please try typing your question or retry shortly.",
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
            "Unable to process voice recording with Gemini right now.",
            code="api_error",
            status_code=502,
        ) from exc
    except Exception as exc:
        logger.exception("Voice processing failed")
        raise GeminiServiceError(
            "Voice processing failed. You can still type your question below.",
            code="voice_error",
            status_code=503,
        ) from exc
    finally:
        # Never retain farmers' voice recordings permanently
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.warning("Failed to remove temporary audio file: %s", temp_path)
