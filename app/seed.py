from __future__ import annotations

from .common import db, ensure_dataset, next_id, parse_datetime, read_csv, to_iso


def seed_appointment_service() -> None:
    ensure_dataset()
    appointments = read_csv("hms_appointments_indian.csv")
    with db("appointment_service.db") as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS appointments (
                appointment_id INTEGER PRIMARY KEY,
                patient_id INTEGER NOT NULL,
                doctor_id INTEGER NOT NULL,
                department TEXT NOT NULL,
                slot_start TEXT NOT NULL,
                slot_end TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                reschedule_count INTEGER NOT NULL DEFAULT 0
            );
            
            CREATE TABLE IF NOT EXISTS patient_projection (
                patient_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1
            );
            
            CREATE TABLE IF NOT EXISTS doctor_projection (
                doctor_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                department TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                max_daily_capacity INTEGER NOT NULL DEFAULT 12,
                clinic_start TEXT NOT NULL DEFAULT '09:00',
                clinic_end TEXT NOT NULL DEFAULT '17:00',
                slot_minutes INTEGER NOT NULL DEFAULT 30
            );
            """
        )
        count = conn.execute("SELECT COUNT(*) AS total FROM appointments").fetchone()["total"]
        if count:
            return
        for row in appointments.to_dict(orient="records"):
            conn.execute(
                """
                INSERT INTO appointments (
                    appointment_id, patient_id, doctor_id, department,
                    slot_start, slot_end, status, created_at, version, reschedule_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 0)
                """,
                (
                    int(row["appointment_id"]),
                    int(row["patient_id"]),
                    int(row["doctor_id"]),
                    row["department"],
                    row["slot_start"],
                    row["slot_end"],
                    row["status"],
                    to_iso(parse_datetime(str(row["created_at"]))),
                ),
            )