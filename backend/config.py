"""Application configuration loaded from environment variables."""

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


class Config:
    """Centralized configuration for NeuralRoots backend."""

    BASE_DIR = BASE_DIR
    HOST = os.getenv("FLASK_HOST", "0.0.0.0")
    # Render assigns PORT automatically; fallback to FLASK_PORT or 5000 locally
    PORT = int(os.getenv("PORT") or os.getenv("FLASK_PORT") or "5000")
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() in ("1", "true", "yes")

    # MongoDB Atlas
    MONGODB_URI = os.getenv("MONGODB_URI", "").strip()
    MONGODB_DATABASE = os.getenv("MONGODB_DATABASE", "neuralroots").strip() or "neuralroots"
    MONGODB_MAX_POOL_SIZE = int(os.getenv("MONGODB_MAX_POOL_SIZE", "20"))
    MONGODB_SERVER_SELECTION_TIMEOUT_MS = int(os.getenv("MONGODB_SERVER_SELECTION_TIMEOUT_MS", "5000"))

    CORS_ORIGINS = [
        origin.strip()
        for origin in os.getenv(
            "CORS_ORIGINS",
            "http://localhost:5173,http://127.0.0.1:5173,https://*.github.io",
        ).split(",")
        if origin.strip()
    ]

    # Google Gemini AI
    DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
    GEMINI_MODEL = os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL
    GEMINI_TIMEOUT_SECONDS = int(os.getenv("GEMINI_TIMEOUT_SECONDS", "25"))
    GEMINI_RETRY_BACKOFF_SECONDS = float(os.getenv("GEMINI_RETRY_BACKOFF_SECONDS", "0.75"))
    GEMINI_RETRY_BUDGET_SECONDS = int(os.getenv("GEMINI_RETRY_BUDGET_SECONDS", "28"))

    # Request limits
    MAX_AUDIO_SIZE_MB = float(os.getenv("MAX_AUDIO_SIZE_MB", "10"))
    MAX_CONTENT_LENGTH = int(MAX_AUDIO_SIZE_MB * 1024 * 1024) + 1024 * 1024
    RATE_LIMIT_AI_PER_MINUTE = int(os.getenv("RATE_LIMIT_AI_PER_MINUTE", "20"))
