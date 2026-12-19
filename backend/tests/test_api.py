"""End-to-end API, MongoDB collection persistence, ObjectId, Gemini AI, and voice tests."""

import io
import json
from types import SimpleNamespace

import mongomock
import pytest

from app import create_app
from config import Config
from database.db import DatabaseConnectionError, reset_client, set_db_override
from services import gemini_service, voice_service


SAMPLE_INPUT = {
    "location": "Nashik, Maharashtra",
    "cropId": "wheat",
    "quantity": 35,
    "unit": "quintals",
    "qualityGrade": "A",
    "harvestDate": "2026-12-16",
    "maxWaitDays": 10,
    "storageAvailability": "proper",
}


@pytest.fixture()
def client(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_test"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "")
    app = create_app({"TESTING": True}, db_override=db)
    with app.test_client() as test_client:
        yield test_client, db
    set_db_override(None)


def test_health_and_non_ai_endpoints_work_without_api_key(client):
    test_client, db = client

    res = test_client.get("/api/health")
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["status"] == "ok"
    assert data["database"]["provider"] == "mongodb_atlas"
    assert data["database"]["connected"] is True
    assert data["geminiConfigured"] is False

    crops_res = test_client.get("/api/crops")
    assert crops_res.status_code == 200
    assert len(crops_res.get_json()["data"]["crops"]) == 6

    markets_res = test_client.get("/api/markets")
    assert markets_res.status_code == 200
    assert len(markets_res.get_json()["data"]["markets"]) == 5


def test_crop_details_submission_and_mongodb_collections(client):
    test_client, db = client

    res = test_client.post("/api/crops/details", json=SAMPLE_INPUT)
    assert res.status_code == 201
    body = res.get_json()["data"]
    assert body["dataSourceInfo"]["mode"] == "demo_fallback"
    assert body["dataSourceInfo"]["demoSource"] == "mapped_mandis"
    assert len(body["markets"]) == 23
    assert body["bestMarket"]["isDemoFallback"] is True
    assert body["bestMarket"]["hasCoordinates"] is True
    assert body["bestMarket"]["distanceKm"] is None
    assert body["bestMarket"]["transportCost"] is None
    assert body["decision"]["action"] == "wait"
    comp_id = body["comparisonId"]
    assert isinstance(comp_id, str) and len(comp_id) == 24

    # Verify documents were inserted into MongoDB collections
    assert db["farmers"].count_documents({}) == 1
    assert db["crops"].count_documents({"recordType": "submission"}) == 1
    assert db["comparison_history"].count_documents({}) == 1

    hist_res = test_client.get("/api/history")
    assert hist_res.status_code == 200
    history = hist_res.get_json()["data"]["history"]
    assert len(history) == 1
    assert history[0]["id"] == comp_id

    detail_res = test_client.get(f"/api/history/{comp_id}")
    assert detail_res.status_code == 200
    assert len(detail_res.get_json()["data"]["entry"]["results"]) == 23

    # Verify explicit legacy_seed backward compatibility still works
    legacy_res = test_client.post("/api/crops/details", json={**SAMPLE_INPUT, "demoSource": "legacy_seed"})
    assert legacy_res.status_code == 201
    assert legacy_res.get_json()["data"]["bestMarket"]["name"] == "Valley Agro Hub"


def test_invalid_object_id_and_not_found_handling(client):
    test_client, _ = client

    bad_id = test_client.get("/api/history/not-a-valid-objectid")
    assert bad_id.status_code == 400
    assert bad_id.get_json()["success"] is False

    missing_id = test_client.get("/api/history/507f1f77bcf86cd799439011")
    assert missing_id.status_code == 404


def test_mongodb_connection_failure_graceful_handling(monkeypatch):
    set_db_override(None)
    reset_client()
    monkeypatch.setattr(Config, "MONGODB_URI", "")

    app = create_app({"TESTING": True})
    with app.test_client() as c:
        health = c.get("/api/health")
        assert health.status_code == 200
        assert health.get_json()["data"]["status"] == "degraded"
        assert health.get_json()["data"]["database"]["connected"] is False

        crops = c.get("/api/crops")
        assert crops.status_code == 503
        body = crops.get_json()
        assert body["success"] is False
        assert body["details"]["code"] == "database_unavailable"
        assert "mongodb+srv" not in json.dumps(body).lower()


def test_crop_validation_and_custom_crop_creation(client):
    test_client, _ = client

    bad_res = test_client.post("/api/crops/details", json={"cropId": "wheat", "quantity": 0})
    assert bad_res.status_code == 400
    assert "details" in bad_res.get_json()

    new_crop = test_client.post(
        "/api/crops",
        json={"name": "Turmeric", "category": "Spice", "referencePricePerQuintal": 7200},
    )
    assert new_crop.status_code == 201
    assert new_crop.get_json()["data"]["crop"]["id"] == "turmeric"


def test_market_compare_sorting_and_filtering(client):
    test_client, _ = client

    res = test_client.post(
        "/api/markets/compare",
        json={"cropInput": SAMPLE_INPUT, "sortBy": "distanceKm", "marketType": "All", "demoSource": "legacy_seed"},
    )
    assert res.status_code == 200
    markets = res.get_json()["data"]["markets"]
    distances = [m["distanceKm"] for m in markets]
    assert distances == sorted(distances)

    filtered = test_client.post(
        "/api/markets/compare",
        json={"cropInput": SAMPLE_INPUT, "marketType": "Cooperative", "demoSource": "legacy_seed"},
    )
    assert filtered.status_code == 200
    assert len(filtered.get_json()["data"]["markets"]) == 1
    assert filtered.get_json()["data"]["markets"][0]["type"] == "Cooperative"


def test_recommendations_and_simulations_persistence(client):
    test_client, db = client

    rec = test_client.post("/api/recommendations", json={"cropInput": SAMPLE_INPUT})
    assert rec.status_code == 200
    rec_data = rec.get_json()["data"]
    assert rec_data["decision"]["action"] == "wait"
    assert isinstance(rec_data["recommendationId"], str)
    assert db["recommendations"].count_documents({}) == 1

    sim = test_client.post(
        "/api/simulator/calculate",
        json={
            "cropId": "wheat",
            "marketId": "valley-hub",
            "scenario": {
                "pricePerQuintal": 2800,
                "quantityQuintals": 35,
                "transportCost": 4000,
                "storageCost": 0,
                "spoilagePct": 0.5,
            },
            "baseline": {
                "pricePerQuintal": 2600,
                "quantityQuintals": 35,
                "transportCost": 4000,
                "storageCost": 0,
                "spoilagePct": 0.5,
            },
            "save": True,
        },
    )
    assert sim.status_code == 200
    sim_data = sim.get_json()["data"]
    assert sim_data["netDifference"] > 0
    assert db["simulations"].count_documents({}) == 1


def test_gemini_missing_api_key_returns_graceful_503(client):
    test_client, _ = client

    res = test_client.post(
        "/api/assistant/chat",
        json={"question": "Which market is best?", "cropInput": SAMPLE_INPUT, "language": "en"},
    )
    assert res.status_code == 503
    body = res.get_json()
    assert body["success"] is False
    assert body["details"]["code"] == "missing_api_key"
    assert body["details"]["fallbackAvailable"] is True


def test_gemini_typed_chat_persists_to_chat_history(client, monkeypatch):
    test_client, db = client
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-fake-key")

    class FakeModels:
        def generate_content(self, model, contents, config):
            if getattr(config, "response_mime_type", None) == "application/json":
                return SimpleNamespace(
                    text=json.dumps({
                        "summary": "Valley Agro Hub gives the highest net proceeds.",
                        "recommendationReason": "Metro Terminal has a higher headline price but higher transport cost.",
                        "expenseInsight": "Transport and mandi fees are already deducted.",
                        "sellingConsiderations": "Future prices are estimates only.",
                    })
                )
            return SimpleNamespace(text="Sell at Valley Agro Hub for the best take-home earnings.")

    monkeypatch.setattr(gemini_service, "_get_client", lambda: SimpleNamespace(models=FakeModels()))

    chat_res = test_client.post(
        "/api/assistant/chat",
        json={"question": "Which market should I sell in?", "cropInput": SAMPLE_INPUT, "language": "te"},
    )
    assert chat_res.status_code == 200
    assert "Valley Agro Hub" in chat_res.get_json()["data"]["answer"]
    assert db["chat_history"].count_documents({"isVoice": False, "language": "te"}) == 1

    hist_res = test_client.get("/api/assistant/history")
    assert hist_res.status_code == 200
    assert len(hist_res.get_json()["data"]["history"]) == 1

    analyze_res = test_client.post(
        "/api/assistant/analyze",
        json={"cropInput": SAMPLE_INPUT, "language": "hi"},
    )
    assert analyze_res.status_code == 200
    assert "summary" in analyze_res.get_json()["data"]["analysis"]


def test_mongodb_connection_logging_once_without_credentials(caplog, monkeypatch):
    import logging
    from database.db import _sanitize_error_detail, set_db_override, init_db

    mongo_client = mongomock.MongoClient()
    db = mongo_client["NeuralRoots"]
    set_db_override(db)
    with caplog.at_level(logging.INFO, logger="database.db"):
        init_db(db)
        # Calling ping/init again should not repeat the connection success log
        init_db(db)
        assert db.command("ping")["ok"] == 1.0

    success_logs = [
        r.getMessage() for r in caplog.records
        if "MongoDB Atlas connection successful" in r.getMessage()
    ]
    assert len(success_logs) == 1
    assert "Database: NeuralRoots" in success_logs[0]
    assert "mongodb_atlas" in success_logs[0]

    secret_exc = RuntimeError("auth failed on mongodb+srv://admin:supersecret@cluster.mongodb.net/NeuralRoots")
    sanitized = _sanitize_error_detail(secret_exc)
    assert "supersecret" not in sanitized
    assert "admin" not in sanitized
    assert "mongodb://***" in sanitized
    set_db_override(None)


def test_voice_input_mocked_persists_chat_history_and_validates_audio(client, monkeypatch):
    test_client, db = client
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-fake-key")

    missing_res = test_client.post("/api/assistant/voice")
    assert missing_res.status_code == 400

    bad_mime_res = test_client.post(
        "/api/assistant/voice",
        data={"audio": (io.BytesIO(b"not-audio"), "malware.exe", "application/x-msdownload")},
        content_type="multipart/form-data",
    )
    assert bad_mime_res.status_code == 400

    empty_res = test_client.post(
        "/api/assistant/voice",
        data={"audio": (io.BytesIO(b""), "empty.webm", "audio/webm")},
        content_type="multipart/form-data",
    )
    assert empty_res.status_code == 400

    class FakeVoiceModels:
        def generate_content(self, model, contents, config):
            return SimpleNamespace(
                text=json.dumps({
                    "transcript": "Which market gives me the most money?",
                    "answer": "Valley Agro Hub gives the highest estimated net proceeds.",
                })
            )

    monkeypatch.setattr(voice_service, "_get_client", lambda: SimpleNamespace(models=FakeVoiceModels()))

    ok_res = test_client.post(
        "/api/assistant/voice",
        data={
            "audio": (io.BytesIO(b"RIFFfakewavbytes"), "question.wav", "audio/wav"),
            "language": "en",
            "cropInput": json.dumps(SAMPLE_INPUT),
        },
        content_type="multipart/form-data",
    )
    assert ok_res.status_code == 200
    voice_data = ok_res.get_json()["data"]
    assert voice_data["transcript"] == "Which market gives me the most money?"
    assert "Valley Agro Hub" in voice_data["answer"]
    assert db["chat_history"].count_documents({"isVoice": True}) == 1
