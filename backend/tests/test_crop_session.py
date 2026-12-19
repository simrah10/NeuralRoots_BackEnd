"""End-to-end tests for conversational step-by-step Gemini AI crop interview sessions."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import mongomock
import pytest

from app import create_app
from config import Config
from database.db import set_db_override
from services import gemini_service
from services.crop_session_service import SESSION_COLLECTION
from services.mandi_import_service import import_mandi_csv_to_db

CSV_PATH = Path(__file__).resolve().parent.parent / "data" / "agmarknet_mandi_prices.csv"


def _fake_client(responses: list[dict]):
    """Build a fake google-genai client returning scripted JSON payloads in sequence."""
    state = {"idx": 0, "calls": []}

    class FakeModels:
        def generate_content(self, model, contents, config):
            state["calls"].append({"model": model, "contents": contents, "config": config})
            payload = responses[state["idx"]]
            state["idx"] += 1
            return SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))

    return SimpleNamespace(models=FakeModels()), state


@pytest.fixture()
def session_env(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_session_test"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "test-fake-gemini-key")
    app = create_app({"TESTING": True}, db_override=db)
    import_mandi_csv_to_db(CSV_PATH, db)
    with app.test_client() as test_client:
        yield test_client, db
    set_db_override(None)


def test_missing_api_key_returns_503_with_manual_fallback(monkeypatch):
    mongo_client = mongomock.MongoClient()
    db = mongo_client["neuralroots_no_key"]
    monkeypatch.setattr(Config, "GEMINI_API_KEY", "")
    app = create_app({"TESTING": True}, db_override=db)

    with app.test_client() as c:
        res = c.post("/api/assistant/crop-session/start", json={"language": "en"})
        assert res.status_code == 503
        body = res.get_json()
        assert body["success"] is False
        assert body["details"]["code"] == "missing_api_key"
        assert body["details"]["manualFormAvailable"] is True
        assert db[SESSION_COLLECTION].count_documents({}) == 0
    set_db_override(None)


def test_full_9_step_interview_multilingual_voice_correction_manual_edit_and_confirm(session_env, monkeypatch):
    client, db = session_env

    scripted_turns = [
        # Start (greeting + Q1 crop)
        {
            "reply": "Namaskaram! I am NeuralRoots AI Assistant. Which crop do you want to sell?",
            "speechText": "Namaskaram! I am NeuralRoots AI Assistant. Which crop do you want to sell?",
            "askedStep": "crop",
        },
        # Turn 1: Telugu/mixed voice answer gives crop + quantity WITHOUT unit -> must clarify unit!
        {
            "transcript": "Nenu vari 20 ammalani anukuntunnanu",
            "detectedLanguage": "mixed",
            "extractedFields": {"cropName": "వరి", "cropId": "rice", "quantity": 20},
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": True,
            "clarificationField": "quantity",
            "confirmationIntent": "none",
            "reply": "Got it, Paddy (20). Is that 20 kg or 20 quintals?",
            "speechText": "Got it, Paddy, 20. Is that 20 kg or 20 quintals?",
            "askedStep": "quantity",
        },
        # Turn 2: Unit + state + district in one multi-detail answer -> skips already-filled steps!
        {
            "transcript": "20 quintals, Andhra Pradesh, Prakasam district",
            "detectedLanguage": "en",
            "extractedFields": {
                "unit": "quintals",
                "state": "Andhra Pradesh",
                "district": "Prakasam",
            },
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Great! I saved 20 quintals in Prakasam, Andhra Pradesh. Which mandi or nearest market is convenient for you? (Optional)",
            "speechText": "Great! Which mandi or nearest market is convenient for you? You can skip this.",
            "askedStep": "market",
        },
        # Turn 3: Skip optional market
        {
            "transcript": "Skip, show me the best nearby mandi",
            "detectedLanguage": "en",
            "extractedFields": {},
            "correctionFields": [],
            "skippedOptionalFields": ["market"],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Okay, I will compare nearby mandis. Is your crop harvested and ready to sell, or is it still growing?",
            "speechText": "Okay, I will compare nearby mandis. Is your crop harvested and ready to sell, or is it still growing?",
            "askedStep": "harvestStatus",
        },
        # Turn 4: Harvested + explicit date + sell timeline
        {
            "transcript": "Harvested yesterday and I want to sell within 5 days",
            "detectedLanguage": "en",
            "extractedFields": {
                "harvestStatus": "harvested",
                "harvestDate": "2026-12-18",
                "sellTimeline": "within 5 days",
                "maxWaitDays": 5,
            },
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Noted, harvested on 2026-12-18 and planning to sell within 5 days. Do you have storage facilities if you decide to wait?",
            "speechText": "Do you have storage facilities if you decide to wait before selling?",
            "askedStep": "storageAvailability",
        },
        # Turn 5: Storage answered (also tries to sneakily overwrite manually edited quantity -> blocked!)
        {
            "transcript": "Basic home storage",
            "detectedLanguage": "en",
            "extractedFields": {"storageAvailability": "basic", "quantity": 999},
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Thanks, basic home storage noted. Do you know your crop variety or grade? (Optional)",
            "speechText": "Do you know your crop variety or grade? You can skip this.",
            "askedStep": "varietyOrGrade",
        },
        # Turn 6: Optional variety + grade -> triggers summary & confirmation request!
        {
            "transcript": "BPT variety, Grade A",
            "detectedLanguage": "en",
            "extractedFields": {"variety": "BPT", "gradeLabel": "Grade A", "qualityGrade": "A"},
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Summary: Rice (Paddy), 25 quintals, Prakasam, Andhra Pradesh, harvested 2026-12-18, sell within 5 days, basic storage, BPT Grade A. Are these details correct? Shall I proceed with market comparison?",
            "speechText": "Summary: Rice, 25 quintals, Prakasam, Andhra Pradesh, harvested 18 December, sell within 5 days, basic storage, BPT Grade A. Are these details correct? Shall I proceed with market comparison?",
            "askedStep": "confirm",
        },
        # Turn 7: Correction during confirmation -> stays in 'confirming'
        {
            "transcript": "Actually change quantity to 30 quintals",
            "detectedLanguage": "en",
            "extractedFields": {"quantity": 30, "unit": "quintals"},
            "correctionFields": ["quantity"],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "edit",
            "reply": "Updated quantity to 30 quintals. Are these details correct? Shall I proceed with market comparison?",
            "speechText": "Updated quantity to 30 quintals. Are these details correct? Shall I proceed with market comparison?",
            "askedStep": "confirm",
        },
        # Turn 8: Farmer explicitly confirms!
        {
            "transcript": "Yes, proceed",
            "detectedLanguage": "en",
            "extractedFields": {},
            "correctionFields": [],
            "skippedOptionalFields": [],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "confirm",
            "reply": "Great! Your details are confirmed and ready for market comparison.",
            "speechText": "Great! Your details are confirmed and ready for market comparison.",
            "askedStep": "confirm",
        },
    ]

    fake_cli, call_state = _fake_client(scripted_turns)
    monkeypatch.setattr(gemini_service, "_get_client", lambda: fake_cli)

    # Start session
    start_res = client.post("/api/assistant/crop-session/start", json={"language": "te"})
    assert start_res.status_code == 201
    s = start_res.get_json()["data"]
    sid = s["sessionId"]
    assert s["language"] == "te"
    assert s["status"] == "collecting"
    assert s["progress"]["progressLabel"] == "Question 1 of 9"
    assert s["tts"]["bcp47"] == "te-IN"
    assert len(s["messages"]) == 1

    # Turn 1: Voice multipart upload (unit missing -> step 2 still incomplete!)
    t1 = client.post(
        "/api/assistant/crop-session/message",
        data={
            "sessionId": sid,
            "language": "te",
            "audio": (io.BytesIO(b"RIFFfakewavdata"), "answer.wav", "audio/wav"),
        },
        content_type="multipart/form-data",
    )
    assert t1.status_code == 200
    d1 = t1.get_json()["data"]
    assert d1["formFields"]["cropId"] == "rice"
    assert d1["formFields"]["quantity"] == 20
    assert d1["formFields"]["unit"] == ""
    assert "crop" in d1["progress"]["completedSteps"]
    assert "quantity" not in d1["progress"]["completedSteps"]
    assert d1["turnResult"]["inputMode"] == "voice"
    assert d1["turnResult"]["needsClarification"] is True
    assert d1["progress"]["currentQuestionNumber"] == 2

    # Turn 2: Multi-field answer completes quantity + state + district, suggests real AGMARKNET mandis!
    t2 = client.post(
        "/api/assistant/crop-session/message",
        json={"sessionId": sid, "message": "20 quintals, Andhra Pradesh, Prakasam district"},
    )
    assert t2.status_code == 200
    d2 = t2.get_json()["data"]
    assert "quantity" in d2["progress"]["completedSteps"]
    assert "state" in d2["progress"]["completedSteps"]
    assert "district" in d2["progress"]["completedSteps"]
    assert d2["progress"]["currentQuestionNumber"] == 5
    assert "Darsi APMC" in d2["suggestedMarkets"]
    assert "Maddipadu APMC" in d2["suggestedMarkets"]

    # Manual form edit via PATCH (change quantity 20 -> 25)
    patch_res = client.patch(f"/api/assistant/crop-session/{sid}", json={"fields": {"quantity": 25}})
    assert patch_res.status_code == 200
    assert patch_res.get_json()["data"]["formFields"]["quantity"] == 25
    assert patch_res.get_json()["data"]["fieldSources"]["quantity"] == "manual"

    # Repeat last prompt works without calling Gemini
    calls_before_repeat = len(call_state["calls"])
    rep = client.post(f"/api/assistant/crop-session/{sid}/repeat")
    assert rep.status_code == 200
    assert rep.get_json()["data"]["tts"]["bcp47"] == "te-IN"
    assert len(call_state["calls"]) == calls_before_repeat

    # Turn 3: Skip optional market
    t3 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "Skip"})
    assert t3.status_code == 200
    assert "market" in t3.get_json()["data"]["skippedOptionalFields"]
    assert "market" in t3.get_json()["data"]["progress"]["completedSteps"]

    # Turn 4: Harvest status + date + sell timeline
    t4 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "Harvested yesterday, sell in 5 days"})
    assert t4.status_code == 200
    assert t4.get_json()["data"]["formFields"]["harvestDate"] == "2026-12-18"
    assert t4.get_json()["data"]["formFields"]["maxWaitDays"] == 5

    # Turn 5: Storage (Gemini tried to set quantity=999 without correctionFields -> manual edit 25 preserved!)
    t5 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "Basic home storage"})
    assert t5.status_code == 200
    assert t5.get_json()["data"]["formFields"]["quantity"] == 25
    assert t5.get_json()["data"]["formFields"]["storageAvailability"] == "basic"

    # Turn 6: Optional variety/grade -> moves to 'confirming', NOT auto-submitted!
    t6 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "BPT, Grade A"})
    assert t6.status_code == 200
    d6 = t6.get_json()["data"]
    assert d6["status"] == "confirming"
    assert d6["readyToSubmit"] is False
    assert d6["progress"]["completedCount"] == 9
    assert db["farmers"].count_documents({}) == 0
    assert db["crops"].count_documents({"recordType": "submission"}) == 0

    # Refusing premature confirm before farmer says yes
    early_confirm = client.post(f"/api/assistant/crop-session/{sid}/confirm", json={"confirmed": False})
    assert early_confirm.status_code == 400

    # Turn 7: Correction with explicit correctionFields=["quantity"] overrides manual edit
    t7 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "Change quantity to 30 quintals"})
    assert t7.status_code == 200
    d7 = t7.get_json()["data"]
    assert d7["formFields"]["quantity"] == 30
    assert d7["status"] == "confirming"

    # Turn 8: Farmer confirms -> status becomes 'confirmed', still doesn't write submission until /confirm!
    t8 = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "Yes, proceed"})
    assert t8.status_code == 200
    d8 = t8.get_json()["data"]
    assert d8["status"] == "confirmed"
    assert d8["readyToSubmit"] is True
    assert d8["submission"]["isDirectlySubmittable"] is True
    assert db["farmers"].count_documents({}) == 0

    # GET session returns full persisted state
    get_res = client.get(f"/api/assistant/crop-session/{sid}")
    assert get_res.status_code == 200
    assert get_res.get_json()["data"]["status"] == "confirmed"

    # Transfer into existing Sell My Crop workflow using real AGMARKNET mandi prices!
    conf_res = client.post(f"/api/assistant/crop-session/{sid}/confirm", json={"confirmed": True})
    assert conf_res.status_code == 201
    cd = conf_res.get_json()["data"]
    assert cd["submitted"] is True
    assert cd["dataSourceInfo"]["mode"] == "agmarknet_mandi"
    assert cd["dataSourceInfo"]["isActualPrice"] is True
    assert cd["bestMarket"]["name"] == "Darsi APMC"
    assert cd["bestMarket"]["pricePerQuintal"] == 3200
    assert cd["session"]["status"] == "submitted"
    assert db["farmers"].count_documents({}) == 1
    assert db["crops"].count_documents({"recordType": "submission"}) == 1
    assert db["comparison_history"].count_documents({}) == 1


def test_confirm_never_invents_missing_harvest_date_or_grade(session_env, monkeypatch):
    client, db = session_env
    fake_cli, _ = _fake_client([
        {
            "reply": "Hello! Which crop do you want to sell?",
            "speechText": "Hello! Which crop do you want to sell?",
            "askedStep": "crop",
        },
        {
            "transcript": "I have 10 quintals of cotton in Prakasam, Andhra Pradesh, harvested, selling today, no storage",
            "detectedLanguage": "en",
            "extractedFields": {
                "cropName": "cotton",
                "cropId": "cotton",
                "quantity": 10,
                "unit": "quintals",
                "state": "Andhra Pradesh",
                "district": "Prakasam",
                "harvestStatus": "harvested",
                "sellTimeline": "today",
                "maxWaitDays": 0,
                "storageAvailability": "none",
            },
            "correctionFields": [],
            "skippedOptionalFields": ["market", "varietyOrGrade"],
            "needsClarification": False,
            "clarificationField": None,
            "confirmationIntent": "none",
            "reply": "Summary ready. Are these details correct? Shall I proceed with market comparison?",
            "speechText": "Summary ready. Are these details correct? Shall I proceed with market comparison?",
            "askedStep": "confirm",
        },
    ])
    monkeypatch.setattr(gemini_service, "_get_client", lambda: fake_cli)

    sid = client.post("/api/assistant/crop-session/start", json={"language": "en"}).get_json()["data"]["sessionId"]
    msg_res = client.post("/api/assistant/crop-session/message", json={"sessionId": sid, "message": "cotton 10q Prakasam AP harvested today no storage"})
    md = msg_res.get_json()["data"]
    assert md["status"] == "confirming"
    # Never fabricated harvestDate or qualityGrade
    assert md["formFields"]["harvestDate"] == ""
    assert md["formFields"]["qualityGrade"] == ""
    assert "harvestDate" in md["submission"]["missingForSubmission"]
    assert "qualityGrade" in md["submission"]["missingForSubmission"]

    # Confirm without providing missing required submission fields returns 400 with exact gaps
    blocked = client.post(f"/api/assistant/crop-session/{sid}/confirm", json={"confirmed": True})
    assert blocked.status_code == 400
    assert "harvestDate" in blocked.get_json()["details"]["missingForSubmission"]
    assert "qualityGrade" in blocked.get_json()["details"]["missingForSubmission"]
    assert db["farmers"].count_documents({}) == 0

    # Once farmer explicitly supplies those two overrides from the form, submit succeeds cleanly!
    ok = client.post(
        f"/api/assistant/crop-session/{sid}/confirm",
        json={"confirmed": True, "overrides": {"harvestDate": "2026-12-19", "qualityGrade": "B"}},
    )
    assert ok.status_code == 201
    assert ok.get_json()["data"]["bestMarket"]["name"] == "Darsi APMC"
    assert ok.get_json()["data"]["bestMarket"]["pricePerQuintal"] == 9200


def test_invalid_session_id_and_initial_form_data(session_env, monkeypatch):
    client, _db = session_env
    assert client.get("/api/assistant/crop-session/bad!!id").status_code == 400
    assert client.get("/api/assistant/crop-session/12345678-1234-1234-1234-1234567890ab").status_code == 404

    fake_cli, _ = _fake_client([
        {
            "reply": "Hi! You already selected Tomato. How much quantity do you have?",
            "speechText": "Hi! You already selected Tomato. How much quantity do you have?",
            "askedStep": "quantity",
        }
    ])
    monkeypatch.setattr(gemini_service, "_get_client", lambda: fake_cli)

    res = client.post(
        "/api/assistant/crop-session/start",
        json={"language": "hi", "initialFormData": {"cropId": "tomato"}},
    )
    assert res.status_code == 201
    data = res.get_json()["data"]
    assert data["formFields"]["cropId"] == "tomato"
    assert data["progress"]["currentQuestionNumber"] == 2
    assert data["tts"]["bcp47"] == "hi-IN"
