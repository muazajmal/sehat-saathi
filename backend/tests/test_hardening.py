"""Regressions for account safety, double bookings, missed danger signs and emergency alerts."""
import hashlib
import hmac
import json
import logging
import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from app import ai, auth, emails, notify, services, triage
from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.models import (Attempt, Case, Charge, Donor, ElderGuardian, EmailJob, Patient, Slot,
                        SosEvent, Tenant)
from app.services import now


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clear_limits(client):
    with SessionLocal() as db:
        db.query(Attempt).delete()
        db.commit()


def phone() -> str:
    return "+92311" + str(uuid.uuid4().int)[:7]


def signup(client, ph, email="", password="secret123"):
    r = client.post("/api/auth/signup", json={"phone": ph, "name": "Test Person", "password": password, "email": email})
    assert r.status_code == 201, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def ask(client, ph, message="mild cough", headers=None, **extra):
    r = client.post("/api/intake", json={"phone": ph, "name": "Test", "message": message, **extra}, headers=headers or {})
    assert r.status_code == 201, r.text
    return r.json()


def approve(client, case, **extra):
    return client.post(f"/api/cases/{case['id']}/approve", json={"staff": "Dr. Test", **extra})


def saved_email(ph):
    with SessionLocal() as db:
        return emails.email_for(db, ph)


# ---------- Account takeover through the password-reset email ----------

def test_public_form_cannot_change_an_accounts_email(client):
    ph = phone()
    signup(client, ph, "owner@example.com")
    ask(client, ph, email="attacker@example.com")
    assert saved_email(ph) == "owner@example.com"
    client.post("/api/auth/forgot", json={"phone": ph})
    with SessionLocal() as db:
        assert db.scalar(select(EmailJob).where(EmailJob.to == "attacker@example.com")) is None


def test_public_form_cannot_add_an_email_to_an_account_without_one(client):
    ph = phone()
    me = signup(client, ph)
    ask(client, ph, email="attacker@example.com")
    assert saved_email(ph) is None
    ask(client, ph, email="me@example.com", headers=me)  # logged in: it really is them
    assert saved_email(ph) == "me@example.com"


def test_email_typed_before_signup_is_not_used_for_the_new_account(client):
    ph = phone()
    ask(client, ph, email="attacker@example.com")
    assert saved_email(ph) == "attacker@example.com"  # guests still get booking emails
    signup(client, ph)
    assert saved_email(ph) is None


def test_changing_the_password_ends_other_sessions(client):
    ph = phone()
    old = signup(client, ph)
    r = client.post("/api/auth/password", json={"old_password": "secret123", "new_password": "newsecret1"}, headers=old)
    assert r.status_code == 200
    assert client.get("/api/auth/me", headers=old).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + r.json()["token"]}).status_code == 200


def test_tokens_from_before_this_version_still_work(client):
    ph = phone()
    signup(client, ph)
    with SessionLocal() as db:
        a = auth.find(db, ph)
    payload = auth._b64(json.dumps({"id": a.id, "role": a.role, "exp": 4102444800}).encode())
    token = payload + "." + auth._b64(hmac.new(auth._secret(), payload.encode(), hashlib.sha256).digest())
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer " + token}).status_code == 200


def test_donor_form_does_not_hand_out_an_existing_donors_key(client):
    ph = phone()
    body = {"phone": ph, "name": "Real Donor", "blood_group": "O+", "area": "Bosan Road", "eligible": True}
    first = client.post("/api/donors", json=body)
    assert first.status_code == 201 and first.json()["token"]
    again = client.post("/api/donors", json={**body, "name": "Somebody Else", "blood_group": "AB-"})
    assert again.status_code == 409
    with SessionLocal() as db:
        d = db.scalar(select(Donor).where(Donor.phone == ph))
        assert (d.name, d.blood_group) == ("Real Donor", "O+")
    me = signup(client, ph)
    assert client.post("/api/donors", json={**body, "name": "New Name"}, headers=me).json()["name"] == "New Name"


# ---------- One slot, one patient ----------

def test_cancelling_twice_or_changing_your_mind_cannot_double_book(client):
    a = ask(client, phone())
    assert approve(client, a).status_code == 200
    slot_id = a["proposed_slot"]["id"]
    reply = lambda v: client.post(f"/api/patient/reply?c={a['id']}&t={a['access_token']}&reply={v}")  # noqa: E731
    assert reply("cancelled").status_code == 200
    with SessionLocal() as db:  # someone else gets the freed time
        db.get(Slot, slot_id).status = "booked"
        db.commit()
    assert reply("cancelled").status_code == 200  # a second tap is harmless
    assert reply("coming").status_code == 409
    with SessionLocal() as db:
        assert db.get(Slot, slot_id).status == "booked"
        assert db.get(Case, a["id"]).patient_reply == "cancelled"


def test_schedule_shows_the_new_patient_after_a_cancellation(client):
    a = ask(client, phone())
    b = ask(client, phone())
    approve(client, a)
    client.post(f"/api/patient/reply?c={a['id']}&t={a['access_token']}&reply=cancelled")
    assert approve(client, b, slot_id=a["proposed_slot"]["id"]).status_code == 200
    # Older request booked into the freed time as well as the newer one: only the live booking counts.
    day = a["proposed_slot"]["starts_at"][:10]
    row = next(s for s in client.get(f"/api/schedule?day={day}").json() if s["id"] == a["proposed_slot"]["id"])
    assert row["case_id"] == b["id"]


def test_two_requests_at_once_cannot_hold_the_same_slot(client, monkeypatch):
    """Another request takes the slot between finding it and holding it."""
    real, stolen = services.find_slot, []

    def racing(db, *args, **kw):
        s = real(db, *args, **kw)
        if s is not None and not stolen:
            stolen.append(s.id)
            with SessionLocal() as other:
                other.get(Slot, s.id).status = "held"
                other.commit()
        return s

    monkeypatch.setattr(services, "find_slot", racing)
    c = ask(client, phone())
    assert stolen and c["proposed_slot"]["id"] != stolen[0]


def test_cannot_confirm_an_appointment_in_the_past(client):
    c = ask(client, phone())
    with SessionLocal() as db:
        db.get(Slot, c["proposed_slot"]["id"]).starts_at = now() - timedelta(hours=3)
        db.commit()
    r = approve(client, c)
    assert r.status_code == 409 and "passed" in r.json()["detail"]
    free = client.get("/api/slots?days=5").json()[-1]
    assert approve(client, c, slot_id=free["id"]).status_code == 200


def test_slot_time_with_a_timezone_is_saved_in_clinic_time(client):
    r = client.post("/api/slots", json={"doctor": "Dr. TZ", "starts_at": "2031-01-05T05:00:00Z"})
    assert r.json()["starts_at"] == "2031-01-05T10:00:00"


# ---------- Danger signs ----------

@pytest.mark.parametrize("message", [
    "I can’t breathe properly",  # the curly apostrophe phones type by default
    "my father has difficulty breathing",
    "trouble breathing since morning",
    "he is not breathing",
    "I think I am having a heart attack",
    "abbu ko dil ka dora para hai",
    "ابو کو دل کا دورہ پڑا ہے",
    "my son drank poison",
    "bachay ne zeher pi liya",
    "بچے نے زہر پی لیا",
    "snake bite on foot",
    "saanp ne kaat liya",
    "سانپ نے کاٹ لیا",
])
def test_danger_signs_are_urgent_without_ai(message):
    assert triage.rules_triage(message).urgency == "urgent"


@pytest.mark.parametrize("message", ["mild cough since two days", "I need a routine follow-up for my blood pressure",
                                     "Haath pe kharish aur rash hai 1 hafte se", "food poisoning last month, fine now"])
def test_ordinary_messages_are_not_urgent(message):
    assert triage.rules_triage(message).urgency != "urgent"


def test_gemini_key_is_never_in_the_url(monkeypatch, caplog):
    monkeypatch.setattr(settings, "gemini_api_key", "SECRET-KEY")
    seen = []

    def post(url, **kw):
        seen.append((str(url) + str(kw.get("params")), kw.get("headers") or {}))
        raise RuntimeError("offline")

    monkeypatch.setattr("httpx.post", post)
    with caplog.at_level(logging.INFO):
        triage.gemini_triage("cough")
        ai.gemini_json("x")
    assert len(seen) == 2
    assert all("SECRET-KEY" not in u and h["x-goog-api-key"] == "SECRET-KEY" for u, h in seen)


def test_odd_ai_answers_cannot_break_a_request(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "k")

    class R:
        def raise_for_status(self): ...
        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(
                {"urgency": "today", "summary": "s", "specialty": "x" * 200, "red_flags": "Chest pain", "confidence": 9})}]}}]}

    monkeypatch.setattr("httpx.post", lambda *a, **k: R())
    t = triage.gemini_triage("cough")
    assert t.specialty == "general" and t.red_flags == ["Chest pain"] and t.confidence == 1.0


# ---------- Emergencies reach the duty doctor ----------

def make_elder(client):
    fam = signup(client, phone())
    e = client.post("/api/me/elders", json={"name": "Nani", "phone": phone()}, headers=fam).json()
    token = e["link"].split("t=")[1]
    return fam, e["id"], token


def test_emergency_button_alerts_the_duty_doctor_without_waiting_for_ai(client, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "escalate", lambda p: calls.append(p) or True)
    monkeypatch.setattr(triage, "gemini_triage", lambda *a, **k: pytest.fail("an emergency must not wait for the AI"))
    _, eid, tok = make_elder(client)
    sos = client.post(f"/api/elder/sos?e={eid}&t={tok}", json={}).json()
    assert len(calls) == 1 and calls[0]["urgency"] == "urgent" and "Elder emergency button" in calls[0]["red_flags"]
    with SessionLocal() as db:
        c = db.get(Case, sos["case_id"])
        assert c.urgency == "urgent" and c.needs_callback
        assert "1122" in c.reply_ur


def test_checkin_help_alerts_the_duty_doctor(client, monkeypatch):
    calls = []
    monkeypatch.setattr(notify, "escalate", lambda p: calls.append(p) or True)
    _, eid, tok = make_elder(client)
    assert client.post(f"/api/checkin?e={eid}&t={tok}&status=help").status_code == 200
    assert len(calls) == 1 and "Elder asked for help" in calls[0]["red_flags"]


# ---------- Deleting an account ----------

def test_delete_account_with_guardians_and_alarms_respects_foreign_keys(client):
    """Postgres enforces foreign keys; SQLite only does when asked, so ask."""
    from app.db import engine

    fam, eid, tok = make_elder(client)
    client.post(f"/api/me/elders/{eid}/guardians", json={"name": "Neighbour", "phone": phone()}, headers=fam)
    client.post(f"/api/elder/sos?e={eid}&t={tok}", json={})

    def fk_on(conn, _rec, _proxy):
        if engine.dialect.name == "sqlite":
            conn.execute("PRAGMA foreign_keys=ON")

    engine.dispose()
    event.listen(engine, "checkout", fk_on)
    try:
        r = client.post("/api/me/delete", json={"password": "secret123"}, headers=fam)
    finally:
        event.remove(engine, "checkout", fk_on)
        engine.dispose()
    assert r.status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(ElderGuardian).where(ElderGuardian.elder_id == eid)) is None
        assert db.scalar(select(SosEvent).where(SosEvent.elder_id == eid)) is None


# ---------- One hospital never sees another's numbers ----------

def test_stats_only_count_this_hospitals_money(client):
    before = client.get("/api/stats").json()["dues_pkr"]
    with SessionLocal() as db:
        t = Tenant(slug=uuid.uuid4().hex, name="Other", status="active", created_at=now())
        p = Patient(phone=phone(), name="", created_at=now())
        db.add_all([t, p])
        db.flush()
        c = Case(patient_id=p.id, message="x", urgency="routine", created_at=now(), hospital_id=t.id)
        db.add(c)
        db.flush()
        db.add(Charge(case_id=c.id, kind="visit", amount_pkr=7777, added_by="x", created_at=now()))
        db.commit()
    assert client.get("/api/stats").json()["dues_pkr"] == before


# ---------- WhatsApp webhook ----------

def wa(mid, text="mild cough", sender="923119998877"):
    return {"entry": [{"changes": [{"value": {"messages": [
        {"id": mid, "from": sender, "type": "text", "text": {"body": text}}]}}]}]}


def test_whatsapp_retry_does_not_make_a_second_case(client):
    mid = "wamid." + uuid.uuid4().hex
    assert len(client.post("/webhook/whatsapp", json=wa(mid)).json()["cases"]) == 1
    assert client.post("/webhook/whatsapp", json=wa(mid)).json()["cases"] == []


def test_whatsapp_signature_is_checked_when_the_secret_is_set(client, monkeypatch):
    monkeypatch.setattr(settings, "whatsapp_app_secret", "s3cret", raising=False)
    raw = json.dumps(wa("wamid." + uuid.uuid4().hex)).encode()
    good = "sha256=" + hmac.new(b"s3cret", raw, hashlib.sha256).hexdigest()
    post = lambda sig: client.post("/webhook/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig})  # noqa: E731
    assert post("sha256=bad").status_code == 403
    assert client.post("/webhook/whatsapp", content=raw).status_code == 403
    assert len(post(good).json()["cases"]) == 1


def test_whatsapp_junk_is_rejected_politely(client):
    assert client.post("/webhook/whatsapp", content=b"not json").status_code == 400
