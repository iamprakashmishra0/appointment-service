from __future__ import annotations

from datetime import timedelta
from time import perf_counter

from fastapi import Query, Request
from pydantic import BaseModel, Field

from .common import (
    AppError,
    create_app,
    db,
    fetch_paginated,
    next_id,
    pagination_meta,
    parse_datetime,
    require_role,
    to_iso,
    utc_now,
)
from .seed import seed_appointment_service

seed_appointment_service()
app = create_app("Appointment Service", "appointment-service")


ACTIVE_STATUSES = {"SCHEDULED", "RESCHEDULED"}


class AppointmentCreate(BaseModel):
    patient_id: int
    doctor_id: int
    department: str
    slot_start: str
    slot_end: str | None = None


class RescheduleRequest(BaseModel):
    slot_start: str
    slot_end: str | None = None
    version: int


class PatientProjectionUpsert(BaseModel):
    patient_id: int
    name: str
    phone: str
    active: bool = True


class DoctorProjectionUpsert(BaseModel):
    doctor_id: int
    name: str
    department: str
    active: bool = True
    max_daily_capacity: int = 12
    clinic_start: str = "09:00"
    clinic_end: str = "17:00"
    slot_minutes: int = 30


def validate_slot(doctor: dict, start, end) -> None:
    from datetime import timezone
    # Convert to IST for comparison (UTC+5:30)
    ist_offset = timezone(timedelta(hours=5, minutes=30))
    start_ist = start.astimezone(ist_offset) if start.tzinfo else start.replace(tzinfo=ist_offset)
    end_ist = end.astimezone(ist_offset) if end.tzinfo else end.replace(tzinfo=ist_offset)
    
    if start < utc_now() + timedelta(hours=2):
        raise AppError("INVALID_SLOT", "Appointments must be booked at least 2 hours in advance.", 400)
    if (end - start) != timedelta(minutes=doctor["slot_minutes"]):
        raise AppError("INVALID_SLOT", f"Slot duration must be exactly {doctor['slot_minutes']} minutes.", 400)
    clinic_start_hour, clinic_start_minute = map(int, doctor["clinic_start"].split(":"))
    clinic_end_hour, clinic_end_minute = map(int, doctor["clinic_end"].split(":"))
    if not (
        (start_ist.hour, start_ist.minute) >= (clinic_start_hour, clinic_start_minute)
        and (end_ist.hour, end_ist.minute) <= (clinic_end_hour, clinic_end_minute)
    ):
        raise AppError("OUTSIDE_CLINIC_HOURS", "Selected slot is outside clinic hours.", 400)


def ensure_no_overlap(conn, patient_id: int, doctor_id: int, start: str, end: str, ignore_appointment_id: int | None = None) -> None:
    clause = ""
    params: list[object] = [start, end]
    if ignore_appointment_id is not None:
        clause = "AND appointment_id != ?"
        params.append(ignore_appointment_id)
    doctor_conflict = conn.execute(
        f"""
        SELECT 1 FROM appointments
        WHERE doctor_id = ? AND status IN ('SCHEDULED', 'RESCHEDULED')
          AND slot_start < ? AND slot_end > ? {clause}
        LIMIT 1
        """,
        [doctor_id, end, start, *([] if ignore_appointment_id is None else [ignore_appointment_id])],
    ).fetchone()
    patient_conflict = conn.execute(
        f"""
        SELECT 1 FROM appointments
        WHERE patient_id = ? AND status IN ('SCHEDULED', 'RESCHEDULED')
          AND slot_start < ? AND slot_end > ? {clause}
        LIMIT 1
        """,
        [patient_id, end, start, *([] if ignore_appointment_id is None else [ignore_appointment_id])],
    ).fetchone()
    if doctor_conflict:
        raise AppError("DOCTOR_CONFLICT", "Doctor already has an overlapping appointment.", 409)
    if patient_conflict:
        raise AppError("PATIENT_CONFLICT", "Patient already has an overlapping appointment.", 409)


def fetch_patient(conn, patient_id: int):
    patient = conn.execute("SELECT * FROM patient_projection WHERE patient_id = ?", (patient_id,)).fetchone()
    if not patient or not patient["active"]:
        raise AppError("PATIENT_NOT_ACTIVE", f"Patient {patient_id} is not active.", 400)
    return dict(patient)


def fetch_doctor(conn, doctor_id: int):
    doctor = conn.execute("SELECT * FROM doctor_projection WHERE doctor_id = ?", (doctor_id,)).fetchone()
    if not doctor or not doctor["active"]:
        raise AppError("DOCTOR_NOT_ACTIVE", f"Doctor {doctor_id} is not active.", 400)
    return dict(doctor)


@app.get("/v1/appointments")
def list_appointments(
    status: str | None = None,
    patient_id: int | None = None,
    doctor_id: int | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
) -> dict:
    with db("appointment_service.db") as conn:
        query = "SELECT * FROM appointments WHERE 1=1"
        params: list[object] = []
        if status:
            query += " AND status = ?"
            params.append(status.upper())
        if patient_id:
            query += " AND patient_id = ?"
            params.append(patient_id)
        if doctor_id:
            query += " AND doctor_id = ?"
            params.append(doctor_id)
        query += " ORDER BY appointment_id"
        items, total = fetch_paginated(conn, query, params, page, page_size)
        return {"items": items, "pagination": pagination_meta(page, page_size, total)}


@app.get("/v1/appointments/{appointment_id}")
def get_appointment(appointment_id: int) -> dict:
    with db("appointment_service.db") as conn:
        appt = conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
        if not appt:
            raise AppError("APPOINTMENT_NOT_FOUND", f"Appointment {appointment_id} was not found.", 404)
        return dict(appt)


@app.post("/v1/appointments", status_code=201)
def book_appointment(payload: AppointmentCreate, request: Request) -> dict:
    require_role(request, {"reception", "admin"})
    with db("appointment_service.db") as conn:
        patient = fetch_patient(conn, payload.patient_id)
        doctor = fetch_doctor(conn, payload.doctor_id)
        if doctor["department"].lower() != payload.department.lower():
            raise AppError("DEPARTMENT_MISMATCH", "Doctor does not belong to the requested department.", 400)
        start = parse_datetime(payload.slot_start)
        end = parse_datetime(payload.slot_end) if payload.slot_end else start + timedelta(minutes=doctor["slot_minutes"])
        validate_slot(doctor, start, end)
        daily_count = conn.execute(
            """
            SELECT COUNT(*) AS total FROM appointments
            WHERE doctor_id = ? AND date(slot_start) = date(?) AND status IN ('SCHEDULED', 'RESCHEDULED', 'COMPLETED')
            """,
            (payload.doctor_id, to_iso(start)),
        ).fetchone()["total"]
        if daily_count >= doctor["max_daily_capacity"]:
            raise AppError("DOCTOR_CAPACITY_EXCEEDED", "Doctor has reached daily capacity.", 409)
        ensure_no_overlap(conn, payload.patient_id, payload.doctor_id, to_iso(start), to_iso(end))
        appointment_id = next_id(conn, "appointments", "appointment_id")
        conn.execute(
            """
            INSERT INTO appointments (
                appointment_id, patient_id, doctor_id, department, slot_start, slot_end,
                status, created_at, version, reschedule_count
            ) VALUES (?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, 1, 0)
            """,
            (appointment_id, payload.patient_id, payload.doctor_id, doctor["department"], to_iso(start), to_iso(end), to_iso(utc_now())),
        )
        app.state.metrics["appointments_created_total"] += 1
        created = dict(conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone())
        return {
            **created,
            "notification": {
                "channel": "ALERT",
                "eventType": "APPOINTMENT_CONFIRMED",
                "message": f"Appointment confirmed for patient {patient['name']}.",
            },
        }


@app.post("/v1/appointments/{appointment_id}/reschedule")
def reschedule_appointment(appointment_id: int, payload: RescheduleRequest, request: Request) -> dict:
    require_role(request, {"reception", "admin"})
    with db("appointment_service.db") as conn:
        current = conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
        if not current:
            raise AppError("APPOINTMENT_NOT_FOUND", f"Appointment {appointment_id} was not found.", 404)
        if current["version"] != payload.version:
            raise AppError("VERSION_CONFLICT", "Appointment version mismatch.", 409)
        if current["reschedule_count"] >= 2:
            raise AppError("RESCHEDULE_LIMIT_REACHED", "Maximum reschedule count reached.", 409)
        current_start = parse_datetime(current["slot_start"])
        if current_start <= utc_now() + timedelta(hours=1):
            raise AppError("RESCHEDULE_WINDOW_CLOSED", "Rescheduling is not allowed within 1 hour of the slot.", 400)
        doctor = fetch_doctor(conn, current["doctor_id"])
        new_start = parse_datetime(payload.slot_start)
        new_end = parse_datetime(payload.slot_end) if payload.slot_end else new_start + timedelta(minutes=doctor["slot_minutes"])
        validate_slot(doctor, new_start, new_end)
        ensure_no_overlap(conn, current["patient_id"], current["doctor_id"], to_iso(new_start), to_iso(new_end), appointment_id)
        conn.execute(
            """
            UPDATE appointments
            SET slot_start = ?, slot_end = ?, status = 'RESCHEDULED', version = version + 1, reschedule_count = reschedule_count + 1
            WHERE appointment_id = ?
            """,
            (to_iso(new_start), to_iso(new_end), appointment_id),
        )
        updated = dict(conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone())
        return {
            **updated,
            "notification": {"channel": "ALERT", "eventType": "APPOINTMENT_RESCHEDULED"},
        }


@app.post("/v1/appointments/{appointment_id}/cancel")
def cancel_appointment(appointment_id: int, request: Request) -> dict:
    require_role(request, {"reception", "admin"})
    with db("appointment_service.db") as conn:
        current = conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
        if not current:
            raise AppError("APPOINTMENT_NOT_FOUND", f"Appointment {appointment_id} was not found.", 404)
        if current["status"] == "CANCELLED":
            raise AppError("ALREADY_CANCELLED", "Appointment is already cancelled.", 409)
        start = parse_datetime(current["slot_start"])
        hours_left = (start - utc_now()).total_seconds() / 3600
        cancellation_policy = "FULL_REFUND" if hours_left > 2 else "FIFTY_PERCENT_CHARGE"
        conn.execute(
            "UPDATE appointments SET status = 'CANCELLED', version = version + 1 WHERE appointment_id = ?",
            (appointment_id,),
        )
        updated = dict(conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone())
        return {
            **updated,
            "billingPolicy": cancellation_policy,
            "notification": {"channel": "ALERT", "eventType": "APPOINTMENT_CANCELLED"},
        }


@app.post("/v1/appointments/{appointment_id}/complete")
def complete_appointment(appointment_id: int, request: Request) -> dict:
    require_role(request, {"doctor", "admin"})
    started = perf_counter()
    with db("appointment_service.db") as conn:
        current = conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
        if not current:
            raise AppError("APPOINTMENT_NOT_FOUND", f"Appointment {appointment_id} was not found.", 404)
        if current["status"] == "CANCELLED":
            raise AppError("INVALID_STATUS", "Cancelled appointments cannot be completed.", 400)
        conn.execute("UPDATE appointments SET status = 'COMPLETED', version = version + 1 WHERE appointment_id = ?", (appointment_id,))
        app.state.metrics["bill_creation_latency_ms"].append(round((perf_counter() - started) * 1000, 2))
        updated = dict(conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone())
        return {
            **updated,
            "nextStep": "Generate bill and optionally charge payment.",
        }


@app.post("/v1/appointments/{appointment_id}/no-show")
def mark_no_show(appointment_id: int, request: Request) -> dict:
    require_role(request, {"reception", "admin"})
    with db("appointment_service.db") as conn:
        current = conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone()
        if not current:
            raise AppError("APPOINTMENT_NOT_FOUND", f"Appointment {appointment_id} was not found.", 404)
        slot_start = parse_datetime(current["slot_start"])
        if utc_now() < slot_start + timedelta(minutes=15):
            raise AppError("GRACE_PERIOD_ACTIVE", "Grace period has not elapsed yet.", 400)
        conn.execute("UPDATE appointments SET status = 'NO_SHOW', version = version + 1 WHERE appointment_id = ?", (appointment_id,))
        updated = dict(conn.execute("SELECT * FROM appointments WHERE appointment_id = ?", (appointment_id,)).fetchone())
        return {
            **updated,
            "billingPolicy": "FULL_CONSULTATION_FEE_OR_MANUAL_REVIEW",
        }


@app.put("/v1/projections/patients/{patient_id}")
def upsert_patient_projection(patient_id: int, payload: PatientProjectionUpsert, request: Request) -> dict:
    require_role(request, {"admin"})
    with db("appointment_service.db") as conn:
        conn.execute(
            """
            INSERT INTO patient_projection (patient_id, name, phone, active)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(patient_id) DO UPDATE SET
                name = excluded.name,
                phone = excluded.phone,
                active = excluded.active
            """,
            (patient_id, payload.name, payload.phone, int(payload.active)),
        )
        return dict(conn.execute("SELECT * FROM patient_projection WHERE patient_id = ?", (patient_id,)).fetchone())


@app.put("/v1/projections/doctors/{doctor_id}")
def upsert_doctor_projection(doctor_id: int, payload: DoctorProjectionUpsert, request: Request) -> dict:
    require_role(request, {"admin"})
    with db("appointment_service.db") as conn:
        conn.execute(
            """
            INSERT INTO doctor_projection (
                doctor_id, name, department, active, max_daily_capacity, clinic_start, clinic_end, slot_minutes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doctor_id) DO UPDATE SET
                name = excluded.name,
                department = excluded.department,
                active = excluded.active,
                max_daily_capacity = excluded.max_daily_capacity,
                clinic_start = excluded.clinic_start,
                clinic_end = excluded.clinic_end,
                slot_minutes = excluded.slot_minutes
            """,
            (
                doctor_id,
                payload.name,
                payload.department,
                int(payload.active),
                payload.max_daily_capacity,
                payload.clinic_start,
                payload.clinic_end,
                payload.slot_minutes,
            ),
        )
        return dict(conn.execute("SELECT * FROM doctor_projection WHERE doctor_id = ?", (doctor_id,)).fetchone())