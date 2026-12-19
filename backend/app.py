"""NeuralRoots – Sell Smart, Not Fast: Flask Backend Entrypoint (MongoDB Atlas)."""

import logging
import re
import sys
import time
from collections import defaultdict, deque

from flask import Flask, request
from flask_cors import CORS

from config import Config
from database.db import DatabaseConnectionError, init_db, ping_db, set_db_override
from routes.ai_routes import ai_bp
from routes.crop_routes import crop_bp
from routes.crop_session_routes import crop_session_bp
from routes.mandi_routes import mandi_bp
from routes.market_routes import market_bp
from routes.recommendation_routes import recommendation_bp
from routes.simulation_routes import simulation_bp
from routes.voice_routes import voice_bp
from services.gemini_service import is_gemini_configured
from services.mandi_service import get_mandi_dataset_metadata
from utils.formatters import api_error, api_success

logging.basicConfig(
    level=logging.INFO,
    format="[%(levelname)s] %(message)s",
    stream=sys.stdout,
    force=False,
)
logger = logging.getLogger(__name__)


def _compile_cors_origins(origins: list[str]) -> list:
    """Convert wildcard origin patterns (e.g. https://*.github.io) to regexes for Flask-CORS."""
    compiled = []
    for origin in origins:
        if "*" in origin:
            pattern = "^" + re.escape(origin).replace(r"\*", "[^/]+") + "$"
            compiled.append(re.compile(pattern))
        else:
            compiled.append(origin)
    return compiled


def create_app(test_config: dict | None = None, db_override=None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = Config.MAX_CONTENT_LENGTH
    if test_config:
        app.config.update(test_config)

    if db_override is not None:
        set_db_override(db_override)
    else:
        set_db_override(None)

    try:
        init_db(db_override)
    except DatabaseConnectionError as exc:
        # Allow app to start so /api/health can report DB status without crashing Render health checks
        logger.warning("MongoDB initialization deferred: %s", exc.message)

    CORS(
        app,
        resources={r"/api/*": {"origins": _compile_cors_origins(Config.CORS_ORIGINS)}},
        supports_credentials=False,
    )

    ai_request_log: dict[str, deque[float]] = defaultdict(deque)

    @app.before_request
    def _rate_limit_ai():
        if not request.path.startswith("/api/assistant/"):
            return None
        if request.method != "POST":
            return None
        # Non-Gemini session actions should never be blocked by AI rate limits
        if request.path.endswith("/repeat") or request.path.endswith("/confirm"):
            return None
        if app.config.get("TESTING") and not app.config.get("ENFORCE_RATE_LIMIT"):
            return None

        client_ip = request.remote_addr or "unknown"
        now = time.time()
        window = 60.0
        timestamps = ai_request_log[client_ip]
        while timestamps and now - timestamps[0] > window:
            timestamps.popleft()
        if len(timestamps) >= Config.RATE_LIMIT_AI_PER_MINUTE:
            return api_error(
                "Too many AI requests. Please wait a moment before asking again.",
                429,
            )
        timestamps.append(now)
        return None

    app.register_blueprint(crop_bp)
    app.register_blueprint(crop_session_bp)
    app.register_blueprint(market_bp)
    app.register_blueprint(mandi_bp)
    app.register_blueprint(recommendation_bp)
    app.register_blueprint(simulation_bp)
    app.register_blueprint(ai_bp)
    app.register_blueprint(voice_bp)

    @app.route("/api/health", methods=["GET"])
    def health():
        db_connected = ping_db()
        mandi_meta = None
        if db_connected:
            try:
                mandi_meta = get_mandi_dataset_metadata()
            except DatabaseConnectionError:
                mandi_meta = None
        return api_success({
            "status": "ok" if db_connected else "degraded",
            "service": "NeuralRoots Backend",
            "database": {
                "provider": "mongodb_atlas",
                "databaseName": Config.MONGODB_DATABASE,
                "connected": db_connected,
            },
            "mandiData": (
                {
                    "hasData": mandi_meta["hasData"],
                    "totalRecords": mandi_meta["totalRecords"],
                    "latestArrivalDate": mandi_meta["latestArrivalDate"],
                    "dataSource": mandi_meta["dataSource"],
                }
                if mandi_meta
                else None
            ),
            "geminiConfigured": is_gemini_configured(),
            "geminiModel": Config.GEMINI_MODEL,
        })

    @app.errorhandler(DatabaseConnectionError)
    def handle_db_error(err):
        return api_error(err.message, 503, details={"code": "database_unavailable"})

    @app.errorhandler(404)
    def not_found(_err):
        return api_error("Endpoint not found.", 404)

    @app.errorhandler(413)
    def payload_too_large(_err):
        return api_error(
            f"Uploaded file or request is too large (max {Config.MAX_AUDIO_SIZE_MB:g} MB).",
            413,
        )

    @app.errorhandler(500)
    def internal_error(_err):
        return api_error("An unexpected server error occurred.", 500)

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG)
