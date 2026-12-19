"""Tests covering Gemini SDK timeout, error handling, context retention, market price grounding, and duplicate submission protection."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import mongomock
import pytest
from google.genai import errors as genai_errors

from app import create_app
from config import Config
from database.db import set_db_override
from services import gemini_service
from services.mandi_import_service import import_mandi_csv_to_db

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "agmarknet_mandi_prices.csv"


@pytest.fixture()
def gemini_env(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_gemini_activation"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-activation-secret-key")
    monkeypatch.setattr(Config, "GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setattr(Config, "GEMINI_TIMEOUT_SECONDS", 17)
    app = create_app({"TESTING": True}, db_override=db)
    import_mandi_csv_to_db(CSV_PATH, db)
    with app.test_client() as client:
        yield client, db
    set_db_override(None)


def test_status_returns_model_without_exposing_api_key(gemini_env):
    client, _db = gemini_env
    res = client.get("/api/assistant/status")
    assert res.status_code == 200
    raw_text = res.get_data(as_text=True)
    assert "test-activation-secret-key" not in raw_text
    data = res.get_json()["data"]
    assert data["configured"] is True
    assert data["model"] == "gemini-3.5-flash-lite"
    assert data["features"]["cropSession"] is True


def test_get_client_applies_configured_timeout_ms(gemini_env):
    _client, _db = gemini_env
    cli = gemini_service._get_client()
    assert cli._api_client._http_options.timeout == 17000


def test_timeout_and_fenced_json_handling(gemini_env, monkeypatch):
    client, _db = gemini_env

    # Timeout returns graceful 504 with manualFormAvailable
    class TimeoutModels:
        def generate_content(self, model, contents, config):
            raise TimeoutError("timed out")

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=TimeoutModels()))
    res = client.post("/api/assistant/crop-session/start", json={"language": "hi"})
    assert res.status_code == 504
    body = res.get_json()
    assert body["details"]["code"] == "timeout"
    assert body["details"]["manualFormAvailable"] is True

    # Markdown-fenced JSON in analyze_market_comparison parses cleanly
    class FencedModels:
        def generate_content(self, model, contents, config):
            return SimpleNamespace(
                text='```json\n{"summary": "Ok", "recommendationReason": "Net best", "expenseInsight": "Fees", "sellingConsiderations": "Est only"}\n```'
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=FencedModels()))
    a_res = client.post(
        "/api/assistant/analyze",
        json={
            "cropInput": {
                "cropId": "wheat",
                "location": "Nashik, Maharashtra",
                "quantity": 10,
                "unit": "quintals",
                "qualityGrade": "A",
                "harvestDate": "2026-12-18",
                "maxWaitDays": 5,
                "storageAvailability": "basic",
            },
            "language": "en",
        },
    )
    assert a_res.status_code == 200
    assert a_res.get_json()["data"]["analysis"]["summary"] == "Ok"


def test_chat_passes_history_and_demo_market_price_fallback(gemini_env, monkeypatch):
    client, _db = gemini_env
    captured = {}

    class CaptureModels:
        def generate_content(self, model, contents, config):
            captured["contents"] = contents
            return SimpleNamespace(text="Demo estimate is illustrative only.")

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=CaptureModels()))
    res = client.post(
        "/api/assistant/chat",
        json={
            "question": "What about my wheat price?",
            "language": "en",
            "history": [
                {"role": "user", "text": "My farm is in Nashik."},
                {"role": "assistant", "text": "Noted Nashik."},
            ],
            "cropInput": {
                "cropId": "wheat",
                "location": "Nashik, Maharashtra",
                "quantity": 15,
                "unit": "quintals",
                "qualityGrade": "B",
                "harvestDate": "2026-12-18",
                "maxWaitDays": 3,
                "storageAvailability": "none",
            },
        },
    )
    assert res.status_code == 200
    assert "My farm is in Nashik." in captured["contents"]
    assert "marketPriceFallback" in captured["contents"]
    assert '"priceType": "DEMO"' in captured["contents"]


def test_crop_session_includes_market_price_preview_and_blocks_duplicate_submit(gemini_env, monkeypatch):
    client, db = gemini_env
    captured_prompts = []
    scripted = [
        {
            "reply": "Namaste! Which crop do you want to sell?",
            "speechText": "Namaste! Which crop do you want to sell?",
            "askedStep": "crop",
        },
        {
            "transcript": "I have 20 quintals of rice in Prakasam, Andhra Pradesh, Darsi APMC, harvested 2026-12-18, sell today, no storage, Grade A",
            "detectedLanguage": "en",
            "extractedFields": {
                "cropId": "rice",
                "cropName": "Rice",
                "quantity": 20,
                "unit": "quintals",
                "state": "Andhra Pradesh",
                "district": "Prakasam",
                "market": "Darsi APMC",
                "harvestStatus": "harvested",
                "harvestDate": "2026-12-18",
                "sellTimeline": "today",
                "maxWaitDays": 0,
                "storageAvailability": "none",
                "qualityGrade": "A",
            },
            "correctionFields": ["cropId", "cropName"],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Summary ready. Are these details correct?",
            "speechText": "Summary ready. Are these details correct?",
            "askedStep": "confirm",
        },
    ]
    idx = {"i": 0}

    class FakeModels:
        def generate_content(self, model, contents, config):
            captured_prompts.append(contents)
            out = scripted[idx["i"]]
            idx["i"] += 1
            return SimpleNamespace(text=json.dumps(out))

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=FakeModels()))

    # Start with wheat -> DEMO fallback preview attached
    s_demo = client.post(
        "/api/assistant/crop-session/start",
        json={"language": "en", "initialFormData": {"cropId": "wheat"}},
    ).get_json()["data"]
    assert s_demo["marketPricePreview"]["priceType"] == "DEMO"
    assert s_demo["marketPricePreview"]["pricePerQuintal"] > 0

    # Real AGMARKNET crop session -> REAL preview + duplicate confirm guard
    sid = s_demo["sessionId"]
    msg = client.post(
        "/api/assistant/crop-session/message",
        json={"sessionId": sid, "message": "rice 20q Prakasam AP Darsi APMC"},
    )
    assert msg.status_code == 200
    md = msg.get_json()["data"]
    assert md["marketPricePreview"]["priceType"] == "REAL"
    assert md["marketPricePreview"]["pricePerQuintal"] == 3200.0
    assert "Verified Market Price Context" in captured_prompts[1]

    first = client.post(f"/api/assistant/crop-session/{sid}/confirm", json={"confirmed": True})
    assert first.status_code == 201
    assert db["farmers"].count_documents({}) == 1

    # Duplicate confirm must NOT create a second farmer/submission record
    second = client.post(f"/api/assistant/crop-session/{sid}/confirm", json={"confirmed": True})
    assert second.status_code == 409
    assert second.get_json()["details"]["code"] == "already_submitted"
    assert db["farmers"].count_documents({}) == 1
    assert db["crops"].count_documents({"recordType": "submission"}) == 1


def test_rate_limit_error_returns_429(gemini_env, monkeypatch):
    client, _db = gemini_env

    class QuotaModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(429, {"error": {"message": "Quota exceeded"}})

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=QuotaModels()))
    res = client.post("/api/assistant/crop-session/start", json={"language": "te"})
    assert res.status_code == 429
    assert res.get_json()["details"]["code"] == "quota_exceeded"


def test_upstream_400_bad_request_preserves_details_and_logs_without_secrets(gemini_env, monkeypatch, caplog):
    import logging

    client, _db = gemini_env

    class BadPayloadModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(
                400,
                {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "Invalid field value test-activation-secret-key and AIzaSyDummyLeak123456789",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.BadRequest",
                                "fieldViolations": [
                                    {
                                        "field": "generationConfig.responseMimeType",
                                        "description": "Unsupported value",
                                    }
                                ],
                            }
                        ],
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=BadPayloadModels()))
    with caplog.at_level(logging.ERROR, logger="services.gemini_service"):
        res = client.post("/api/assistant/crop-session/start", json={"language": "en"})

    assert res.status_code == 502
    raw = res.get_data(as_text=True)
    assert "test-activation-secret-key" not in raw
    assert "AIzaSyDummyLeak123456789" not in raw
    details = res.get_json()["details"]
    assert details["code"] == "invalid_request"
    assert details["upstreamStatus"] == 400
    assert details["upstreamErrorStatus"] == "INVALID_ARGUMENT"
    assert details["fieldViolations"] == [
        {"field": "generationConfig.responseMimeType", "description": "Unsupported value"}
    ]
    assert details["manualFormAvailable"] is True
    assert any(
        "http_status=400" in r.getMessage() and "test-activation-secret-key" not in r.getMessage()
        for r in caplog.records
    )


def test_upstream_400_api_key_reason_vs_casual_mention_vs_restricted_vs_404(gemini_env, monkeypatch):
    client, _db = gemini_env

    # 1. Exact Google ErrorInfo reason API_KEY_INVALID -> 503 invalid_api_key
    class InvalidKeyModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(
                400,
                {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "API key not valid. Please pass a valid API key.",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "API_KEY_INVALID",
                            }
                        ],
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=InvalidKeyModels()))
    r1 = client.post("/api/assistant/crop-session/start", json={"language": "en"})
    assert r1.status_code == 503
    assert r1.get_json()["details"]["code"] == "invalid_api_key"
    assert r1.get_json()["details"]["upstreamReason"] == "API_KEY_INVALID"

    # 2. Casual mention of "api key" in a non-auth 400 -> 502 invalid_request (NOT misreported as invalid key)
    class CasualMentionModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(
                400,
                {
                    "error": {
                        "code": 400,
                        "status": "INVALID_ARGUMENT",
                        "message": "Request parameter conflict unrelated to api key metadata.",
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=CasualMentionModels()))
    r2 = client.post("/api/assistant/crop-session/start", json={"language": "en"})
    assert r2.status_code == 502
    assert r2.get_json()["details"]["code"] == "invalid_request"

    # 3. 403 / API_KEY_HTTP_REFERRER_BLOCKED -> 503 api_key_restricted
    class RestrictedModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(
                403,
                {
                    "error": {
                        "code": 403,
                        "status": "PERMISSION_DENIED",
                        "message": "Requests from referer are blocked.",
                        "details": [
                            {
                                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                "reason": "API_KEY_HTTP_REFERRER_BLOCKED",
                            }
                        ],
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=RestrictedModels()))
    r3 = client.post("/api/assistant/crop-session/start", json={"language": "en"})
    assert r3.status_code == 503
    assert r3.get_json()["details"]["code"] == "api_key_restricted"
    assert r3.get_json()["details"]["upstreamReason"] == "API_KEY_HTTP_REFERRER_BLOCKED"

    # 4. 404 NOT_FOUND -> 502 model_not_found
    class NotFoundModels:
        def generate_content(self, model, contents, config):
            raise genai_errors.APIError(
                404,
                {
                    "error": {
                        "code": 404,
                        "status": "NOT_FOUND",
                        "message": "models/gemini-missing-test is not found",
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=NotFoundModels()))
    r4 = client.post("/api/assistant/crop-session/start", json={"language": "en"})
    assert r4.status_code == 502
    assert r4.get_json()["details"]["code"] == "model_not_found"


def test_default_model_fallback_and_all_gemini_services_use_configured_model(gemini_env, monkeypatch):
    import importlib
    import io
    import config as config_module
    from services import voice_service

    # 1. Verify default fallback when GEMINI_MODEL env var is unset or whitespace-only
    original_config_cls = config_module.Config
    try:
        monkeypatch.delenv("GEMINI_MODEL", raising=False)
        reloaded = importlib.reload(config_module)
        assert reloaded.Config.DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
        assert reloaded.Config.GEMINI_MODEL == "gemini-3.5-flash-lite"

        monkeypatch.setenv("GEMINI_MODEL", "   ")
        reloaded = importlib.reload(config_module)
        assert reloaded.Config.GEMINI_MODEL == "gemini-3.5-flash-lite"
    finally:
        config_module.Config = original_config_cls

    # Restore test key/model on active Config and override GEMINI_MODEL to verify every endpoint uses it
    client, _db = gemini_env
    override_model = "gemini-3.5-flash-override-test"
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-activation-secret-key")
    monkeypatch.setattr(Config, "GEMINI_MODEL", override_model)

    observed_models = []

    class RecordingModels:
        def generate_content(self, model, contents, config):
            observed_models.append(model)
            mime = getattr(config, "response_mime_type", None)
            prompt_text = str(contents)
            if mime == "application/json":
                if "9-step interview order:" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps({
                            "reply": "Hello! Which crop?",
                            "speechText": "Hello! Which crop?",
                            "askedStep": "crop",
                        })
                    )
                if "9-step interview schema" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps({
                            "transcript": "wheat",
                            "detectedLanguage": "en",
                            "extractedFields": {"cropId": "wheat", "cropName": "Wheat"},
                            "correctionFields": [],
                            "skippedOptionalFields": [],
                            "needsClarification": False,
                            "clarificationField": None,
                            "confirmationIntent": "none",
                            "reply": "How much quantity?",
                            "speechText": "How much quantity?",
                            "askedStep": "quantity",
                        })
                    )
                if "transcript" in prompt_text and "answer" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps({
                            "transcript": "Which mandi?",
                            "answer": "Check net proceeds.",
                        })
                    )
                return SimpleNamespace(
                    text=json.dumps({
                        "summary": "Summary",
                        "recommendationReason": "Reason",
                        "expenseInsight": "Expense",
                        "sellingConsiderations": "Risk",
                    })
                )
            return SimpleNamespace(text="Grounded answer.")

    fake_client = SimpleNamespace(models=RecordingModels())
    monkeypatch.setattr(gemini_service, "_get_client", lambda: fake_client)
    monkeypatch.setattr(voice_service, "_get_client", lambda: fake_client)

    sample_crop_input = {
        "cropId": "wheat",
        "location": "Nashik, Maharashtra",
        "quantity": 10,
        "unit": "quintals",
        "qualityGrade": "A",
        "harvestDate": "2026-12-18",
        "maxWaitDays": 5,
        "storageAvailability": "basic",
    }

    health = client.get("/api/health").get_json()["data"]
    assert health["geminiModel"] == override_model

    status = client.get("/api/assistant/status").get_json()["data"]
    assert status["model"] == override_model

    start_res = client.post("/api/assistant/crop-session/start", json={"language": "en"})
    assert start_res.status_code == 201
    sid = start_res.get_json()["data"]["sessionId"]

    msg_res = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "wheat"})
    assert msg_res.status_code == 200

    chat_res = client.post("/api/assistant/chat", json={"question": "Best market?", "cropInput": sample_crop_input, "language": "en"})
    assert chat_res.status_code == 200
    assert chat_res.get_json()["data"]["model"] == override_model

    analyze_res = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert analyze_res.status_code == 200
    assert analyze_res.get_json()["data"]["model"] == override_model

    explain_res = client.post("/api/assistant/explain-recommendation", json={"cropInput": sample_crop_input, "language": "en"})
    assert explain_res.status_code == 200
    assert explain_res.get_json()["data"]["model"] == override_model

    voice_res = client.post(
        "/api/assistant/voice",
        data={
            "audio": (io.BytesIO(b"RIFFfakewavbytes"), "q.wav", "audio/wav"),
            "language": "en",
            "cropInput": json.dumps(sample_crop_input),
        },
        content_type="multipart/form-data",
    )
    assert voice_res.status_code == 200
    assert voice_res.get_json()["data"]["model"] == override_model

    # All 6 generate_content calls across interview start/message, chat, analyze, explain, and voice used the configured model
    assert len(observed_models) == 6
    assert all(m == override_model for m in observed_models)


def test_upstream_504_and_503_controlled_single_retry_and_budget_guard(gemini_env, monkeypatch):
    import time as time_module
    import httpx2

    client, db = gemini_env
    monkeypatch.setattr(Config, "GEMINI_RETRY_BACKOFF_SECONDS", 0.5)
    monkeypatch.setattr(Config, "GEMINI_RETRY_BUDGET_SECONDS", 28)

    sleeps = []
    monkeypatch.setattr(time_module, "sleep", lambda s: sleeps.append(s))

    sample_crop_input = {
        "cropId": "wheat",
        "location": "Nashik, Maharashtra",
        "quantity": 10,
        "unit": "quintals",
        "qualityGrade": "A",
        "harvestDate": "2026-12-18",
        "maxWaitDays": 5,
        "storageAvailability": "basic",
    }

    # 1. Fast transient 504 DEADLINE_EXCEEDED on /api/assistant/analyze -> retries once and succeeds
    calls = {"n": 0}

    class Flaky504Models:
        def generate_content(self, model, contents, config):
            calls["n"] += 1
            if calls["n"] == 1:
                raise genai_errors.APIError(
                    504,
                    {
                        "error": {
                            "code": 504,
                            "status": "DEADLINE_EXCEEDED",
                            "message": "Deadline expired before operation could complete.",
                        }
                    },
                )
            return SimpleNamespace(
                text=json.dumps({
                    "summary": "Recovered on retry",
                    "recommendationReason": "Net best",
                    "expenseInsight": "Fees included",
                    "sellingConsiderations": "Estimates only",
                })
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=Flaky504Models()))
    res = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res.status_code == 200
    assert res.get_json()["data"]["analysis"]["summary"] == "Recovered on retry"
    assert calls["n"] == 2
    assert sleeps == [0.5]
    assert db["chat_history"].count_documents({}) == 0

    # 2. Persistent 504 -> stops after 2 total attempts (at most 1 retry) with actionable metadata
    sleeps.clear()
    calls["n"] = 0

    class Always504Models:
        def generate_content(self, model, contents, config):
            calls["n"] += 1
            raise genai_errors.APIError(
                504,
                {
                    "error": {
                        "code": 504,
                        "status": "DEADLINE_EXCEEDED",
                        "message": "Deadline expired before operation could complete.",
                    }
                },
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=Always504Models()))
    res2 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res2.status_code == 504
    body2 = res2.get_json()
    assert calls["n"] == 2
    assert len(sleeps) == 1
    assert body2["details"]["code"] == "timeout"
    assert body2["details"]["upstreamStatus"] == 504
    assert body2["details"]["upstreamErrorStatus"] == "DEADLINE_EXCEEDED"
    assert body2["details"]["retryable"] is True
    assert body2["details"]["attemptsMade"] == 2
    assert body2["details"]["fallbackAvailable"] is True
    assert "safe" in body2["error"].lower()

    # 3. Slow 504 exhausting budget -> skips retry (attemptsMade == 1)
    sleeps.clear()
    calls["n"] = 0
    clock_ticks = iter([100.0, 125.0])  # started=100s, after attempt 1=125s -> 25s elapsed > 28s budget
    monkeypatch.setattr(time_module, "monotonic", lambda: next(clock_ticks))
    res3 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res3.status_code == 504
    assert calls["n"] == 1
    assert sleeps == []
    assert res3.get_json()["details"]["attemptsMade"] == 1

    # 4. Non-retryable 400 INVALID_ARGUMENT -> never retries
    monkeypatch.setattr(time_module, "monotonic", lambda: 100.0)
    sleeps.clear()
    calls["n"] = 0

    class NonRetryable400Models:
        def generate_content(self, model, contents, config):
            calls["n"] += 1
            raise genai_errors.APIError(
                400,
                {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Bad payload"}},
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=NonRetryable400Models()))
    res4 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res4.status_code == 502
    assert calls["n"] == 1
    assert sleeps == []
    assert res4.get_json()["details"]["retryable"] is False
    assert res4.get_json()["details"]["attemptsMade"] == 1

    # 5. Client-side httpx2.TimeoutException maps cleanly to 504 timeout (not 503 network_or_unknown)
    class Httpx2TimeoutModels:
        def generate_content(self, model, contents, config):
            raise httpx2.TimeoutException("read timeout")

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=Httpx2TimeoutModels()))
    res5 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res5.status_code == 504
    assert res5.get_json()["details"]["code"] == "timeout"
    assert res5.get_json()["details"]["retryable"] is True

    # 6. Transient 503 UNAVAILABLE retries once and succeeds
    sleeps.clear()
    calls["n"] = 0

    class Flaky503Models:
        def generate_content(self, model, contents, config):
            calls["n"] += 1
            if calls["n"] == 1:
                raise genai_errors.APIError(
                    503,
                    {"error": {"code": 503, "status": "UNAVAILABLE", "message": "Service overloaded"}},
                )
            return SimpleNamespace(
                text=json.dumps({
                    "summary": "Recovered from 503",
                    "recommendationReason": "Reason",
                    "expenseInsight": "Expense",
                    "sellingConsiderations": "Risk",
                })
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=Flaky503Models()))
    res6 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res6.status_code == 200
    assert calls["n"] == 2
    assert sleeps == [0.5]

    # 7. Attempt 2 per-request http_options.timeout is capped to remaining budget (total <= 28s < 30s frontend timeout)
    monkeypatch.setattr(Config, "GEMINI_TIMEOUT_SECONDS", 25)
    monkeypatch.setattr(Config, "GEMINI_RETRY_BACKOFF_SECONDS", 0.75)
    monkeypatch.setattr(Config, "GEMINI_RETRY_BUDGET_SECONDS", 28)
    clock_ticks_2 = iter([100.0, 110.2])  # started=100.0, after attempt 1=110.2 -> remaining=17.05s -> 17000ms cap
    monkeypatch.setattr(time_module, "monotonic", lambda: next(clock_ticks_2))
    observed_timeouts = []

    class CapCheckModels:
        def generate_content(self, model, contents, config):
            observed_timeouts.append(config.http_options.timeout)
            if len(observed_timeouts) == 1:
                raise genai_errors.APIError(
                    503,
                    {"error": {"code": 503, "status": "UNAVAILABLE", "message": "Temporary overload"}},
                )
            return SimpleNamespace(
                text=json.dumps({
                    "summary": "Capped retry ok",
                    "recommendationReason": "Reason",
                    "expenseInsight": "Expense",
                    "sellingConsiderations": "Risk",
                })
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=CapCheckModels()))
    res7 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res7.status_code == 200
    assert observed_timeouts == [25000, 17000]
    assert 10.2 + 0.75 + (observed_timeouts[1] / 1000.0) <= 28.0

    # 8. Attempt 1 timeout cannot exceed configured budget even if GEMINI_TIMEOUT_SECONDS > GEMINI_RETRY_BUDGET_SECONDS
    monkeypatch.setattr(Config, "GEMINI_TIMEOUT_SECONDS", 40)
    monkeypatch.setattr(Config, "GEMINI_RETRY_BUDGET_SECONDS", 28)
    monkeypatch.setattr(time_module, "monotonic", lambda: 100.0)
    observed_timeouts.clear()

    class SingleSuccessModels:
        def generate_content(self, model, contents, config):
            observed_timeouts.append(config.http_options.timeout)
            return SimpleNamespace(
                text=json.dumps({
                    "summary": "Ok",
                    "recommendationReason": "Reason",
                    "expenseInsight": "Expense",
                    "sellingConsiderations": "Risk",
                })
            )

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=SingleSuccessModels()))
    res8 = client.post("/api/assistant/analyze", json={"cropInput": sample_crop_input, "language": "en"})
    assert res8.status_code == 200
    assert observed_timeouts == [28000]


def test_env_var_model_precedence_over_default(monkeypatch):
    import importlib
    import config as config_module

    original_config_cls = config_module.Config
    try:
        monkeypatch.setenv("GEMINI_MODEL", "gemini-env-override-check")
        reloaded = importlib.reload(config_module)
        assert reloaded.Config.DEFAULT_GEMINI_MODEL == "gemini-3.5-flash-lite"
        assert reloaded.Config.GEMINI_MODEL == "gemini-env-override-check"
    finally:
        config_module.Config = original_config_cls
