"""Business rules. The one rule that matters:

    Sehat Saathi never diagnoses and never confirms a booking. A doctor does.

The AI may only *hold* a slot and *suggest* an urgency. Booking, rejecting
and closing a callback all require a named staff member.
"""
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import notify
from .config import settings
from .models import AuditEvent, Case, Patient, Slot
from .languages import reply
from .triage import merge_flags, rules_triage, triage


def now() -> datetime:
    return datetime.now(settings.tz).replace(tzinfo=None, microsecond=0)


def audit(db: Session, actor: str, action: str, detail: str = "", case_id: int | None = None):
    db.add(AuditEvent(case_id=case_id, actor=actor, action=action, detail=detail, at=now()))


def _end_of_today() -> datetime:
    t = now()
    return t.replace(hour=23, minute=59, second=59)


def find_slot(db: Session, urgency: str, specialty: str, hospital_id: int = 1) -> Slot | None:
    """Earliest open slot at this hospital that fits the urgency. Prefers the right specialty."""
    q = (select(Slot).where(Slot.status == "open", Slot.starts_at >= now(), Slot.hospital_id == hospital_id)
         .order_by(Slot.starts_at))
    if urgency in ("urgent", "today"):
        q = q.where(Slot.starts_at <= _end_of_today())
    slots = list(db.scalars(q))
    if not slots:
        return None
    for s in slots:
        if s.specialty == specialty:
            return s
    return slots[0]


def take_slot(db: Session, slot: Slot) -> bool:
    """Hold a slot only if it is still open. The database decides, so two people can never both get it."""
    got = db.execute(update(Slot).where(Slot.id == slot.id, Slot.status == "open").values(status="held")
                     .execution_options(synchronize_session=False)).rowcount == 1
    db.refresh(slot)
    return got


def hold_slot(db: Session, urgency: str, specialty: str, hospital_id: int) -> Slot | None:
    for _ in range(40):  # someone else just took it: try the next one
        slot = find_slot(db, urgency, specialty, hospital_id)
        if slot is None or take_slot(db, slot):
            return slot
    return None


def _patient(db: Session, phone: str, name: str) -> Patient:
    patient = db.scalar(select(Patient).where(Patient.phone == phone))
    if patient is None:
        patient = Patient(phone=phone, name=name or "", created_at=now())
        db.add(patient)
        try:
            db.commit()
        except IntegrityError:  # the same new patient pressed send twice
            db.rollback()
            patient = db.scalar(select(Patient).where(Patient.phone == phone))
    elif name and not patient.name:
        patient.name = name
    return patient


def case_payload(case: Case) -> dict:
    return {
        "id": case.id,
        "phone": case.patient.phone,
        "name": case.patient.name,
        "urgency": case.urgency,
        "summary": case.summary,
        "red_flags": case.red_flags,
        "message": case.message,
    }


def _hospital_name(db: Session, case: Case) -> str:
    from .models import Tenant
    t = db.get(Tenant, case.hospital_id or 1)
    return t.name if t else settings.clinic_name


def create_intake(db: Session, phone: str, name: str, message: str, channel: str,
                  quick_answers: dict | None = None, hospital_id: int = 1,
                  emergency: str = "", language: str = "") -> Case:
    """`emergency` (a danger-sign label) is for help buttons: always urgent, with no wait for the AI."""
    from .auth import tidy_phone
    phone = tidy_phone(phone)  # "0300 1234567" and "+923001234567" are the same patient
    # The AI can take seconds, so ask it before touching the database.
    result = rules_triage(message) if emergency else triage(message)
    if emergency:
        result.urgency, result.confidence = "urgent", 1.0
        result.red_flags = merge_flags([emergency], result.red_flags)
        result.language = language or result.language
        result.reply_ur = reply("urgent", result.language)
    if quick_answers:
        from . import quick

        result = quick.apply(result, quick_answers)
    patient = _patient(db, phone, name)

    case = Case(
        patient_id=patient.id,
        channel=channel,
        message=message,
        language=result.language,
        urgency=result.urgency,
        summary=result.summary,
        red_flags=result.red_flags,
        specialty=result.specialty,
        reply_ur=result.reply_ur,
        engine=result.engine,
        confidence=result.confidence,
        needs_callback=result.urgency == "urgent",
        created_at=now(),
        hospital_id=hospital_id,
    )
    slot = hold_slot(db, result.urgency, result.specialty, hospital_id)
    if slot:
        case.proposed_slot_id = slot.id
    db.add(case)
    db.flush()

    audit(db, "ai", "triaged", f"{result.urgency} via {result.engine}", case.id)
    if slot:
        audit(db, "ai", "slot_held", f"{slot.doctor} {slot.starts_at:%a %H:%M}", case.id)
    db.commit()
    db.refresh(case)

    notify.send_whatsapp(patient.phone, result.reply_ur)
    if case.needs_callback:
        if notify.escalate(case_payload(case)):
            audit(db, "system", "escalated", "Duty doctor alerted for a call-back (n8n)", case.id)
        else:
            audit(db, "system", "escalation_pending", "Call-back needed. Alert not sent; desk shows it at the top.", case.id)
        db.commit()
    return case


def get_case(db: Session, case_id: int) -> Case:
    case = db.get(Case, case_id)
    if case is None:
        raise HTTPException(404, f"Case {case_id} not found")
    return case


def _require_pending(case: Case):
    if case.status != "pending_review":
        raise HTTPException(409, f"Case {case.id} is already {case.status.replace('_', ' ')}")


def _is_past(slot: Slot) -> bool:
    return slot.starts_at + timedelta(minutes=slot.minutes) <= now()


def approve(db: Session, case_id: int, staff: str, slot_id: int | None, note: str) -> Case:
    case = get_case(db, case_id)
    _require_pending(case)

    if slot_id and slot_id != case.proposed_slot_id:
        new_slot = db.get(Slot, slot_id)
        if new_slot is not None and (new_slot.hospital_id or 1) != (case.hospital_id or 1):
            raise HTTPException(422, "That slot belongs to another hospital.")
        if new_slot is not None and _is_past(new_slot):
            raise HTTPException(409, "That time has passed. Pick another.")
        if new_slot is None or not take_slot(db, new_slot):
            raise HTTPException(409, "That slot is no longer open. Pick another.")
        if case.proposed_slot:
            case.proposed_slot.status = "open"
        case.proposed_slot_id = new_slot.id
        db.flush()
        db.refresh(case)

    if case.proposed_slot is None:
        raise HTTPException(409, "No slot attached. Choose a slot before approving.")
    if _is_past(case.proposed_slot):
        raise HTTPException(409, "The held time has passed. Pick another time.")

    case.proposed_slot.status = "booked"
    case.status = "approved"
    case.reviewed_by = staff
    case.review_note = note or None
    case.reviewed_at = now()
    s = case.proposed_slot
    audit(db, staff, "approved", f"Booked {s.doctor} {s.starts_at:%a %d %b %H:%M}. {note}".strip(), case.id)
    db.commit()

    notify.send_whatsapp(
        case.patient.phone,
        reply(
            "confirmed",
            case.language,
            date=f"{s.starts_at:%d-%m-%Y}",
            time=f"{s.starts_at:%I:%M %p}",
            doctor=s.doctor,
            clinic=_hospital_name(db, case),
        ),
    )
    return case


def reject(db: Session, case_id: int, staff: str, note: str) -> Case:
    case = get_case(db, case_id)
    _require_pending(case)
    if case.proposed_slot:
        case.proposed_slot.status = "open"
    case.status = "rejected"
    case.reviewed_by = staff
    case.review_note = note
    case.reviewed_at = now()
    audit(db, staff, "rejected", note, case.id)
    db.commit()
    notify.send_whatsapp(case.patient.phone, reply("declined", case.language))
    return case


def mark_called(db: Session, case_id: int, staff: str, note: str) -> Case:
    case = get_case(db, case_id)
    if not case.needs_callback:
        raise HTTPException(409, "This case was not flagged for a call-back.")
    if case.called_back:
        raise HTTPException(409, "Call-back already logged.")
    case.called_back = True
    audit(db, staff, "called_back", note, case.id)
    db.commit()
    return case
