from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
import zipfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DATA_DIR = BASE_DIR / "dataset"
RAW_ZIP_PATH = BASE_DIR / "HMS_Dataset.zip"
DB_DIR = BASE_DIR / "service_data"
DB_DIR.mkdir(exist_ok=True)

ROLE_HEADER = "x-role"
CORRELATION_HEADER = "x-correlation-id"


class AppError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class JsonLogFormatter(logging.Formatter):
    EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]{2})[A-Za-z0-9._%+-]*(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")
    PHONE_RE = re.compile(r"\b(\d{2})\d{5,6}(\d{2})\b")

    @classmethod
    def mask(cls, value: str) -> str:
        value = cls.EMAIL_RE.sub(r"\1***\2", value)
        value = cls.PHONE_RE.sub(r"\1******\2", value)
        return value

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": utc_now().isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": self.mask(record.getMessage()),
        }
        correlation_id = getattr(record, "correlation_id", None)
        if correlation_id:
            payload["correlationId"] = correlation_id
        return json.dumps(payload)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def utc_now() -> datetime:
    return datetime.now(UTC)


def parse_datetime(value: str) -> datetime:
    clean = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(clean)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def to_iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def ensure_dataset() -> None:
    if RAW_DATA_DIR.exists() and list(RAW_DATA_DIR.glob("*.csv")):
        return
    RAW_DATA_DIR.mkdir(exist_ok=True)
    with zipfile.ZipFile(RAW_ZIP_PATH) as archive:
        archive.extractall(RAW_DATA_DIR)


def read_csv(name: str) -> pd.DataFrame:
    ensure_dataset()
    return pd.read_csv(RAW_DATA_DIR / name)


@contextmanager
def db(db_name: str) -> Iterable[sqlite3.Connection]:
    conn = sqlite3.connect(DB_DIR / db_name)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def pagination_meta(page: int, page_size: int, total: int) -> dict[str, int]:
    return {"page": page, "pageSize": page_size, "total": total}


def require_role(request: Request, allowed_roles: set[str]) -> str:
    role = request.headers.get(ROLE_HEADER, "").lower()
    if role not in allowed_roles:
        raise AppError("FORBIDDEN", f"Role must be one of: {', '.join(sorted(allowed_roles))}", 403)
    return role


def fetch_paginated(
    conn: sqlite3.Connection, query: str, params: list[Any], page: int, page_size: int
) -> tuple[list[dict[str, Any]], int]:
    count_query = f"SELECT COUNT(*) AS total FROM ({query})"
    total = conn.execute(count_query, params).fetchone()["total"]
    paginated = f"{query} LIMIT ? OFFSET ?"
    rows = conn.execute(paginated, [*params, page_size, (page - 1) * page_size]).fetchall()
    return [dict(row) for row in rows], total


def next_id(conn: sqlite3.Connection, table_name: str, id_column: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX({id_column}), 0) + 1 AS next_id FROM {table_name}").fetchone()
    return int(row["next_id"])


def create_app(title: str, service_name: str) -> FastAPI:
    logger = get_logger(service_name)
    app = FastAPI(title=title, version="1.0.0", openapi_url="/openapi.json", docs_url="/docs")
    app.state.service_name = service_name
    app.state.metrics = {
        "appointments_created_total": 0,
        "bill_creation_latency_ms": [],
        "payments_failed_total": 0,
    }

    @app.middleware("http")
    async def with_correlation(request: Request, call_next: Callable[[Request], Any]) -> Any:
        correlation_id = request.headers.get(CORRELATION_HEADER, str(uuid.uuid4()))
        request.state.correlation_id = correlation_id
        logger.info(
            "request_started %s %s",
            request.method,
            request.url.path,
            extra={"correlation_id": correlation_id},
        )
        response = await call_next(request)
        response.headers[CORRELATION_HEADER] = correlation_id
        logger.info(
            "request_completed %s %s %s",
            request.method,
            request.url.path,
            response.status_code,
            extra={"correlation_id": correlation_id},
        )
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.code,
                "message": exc.message,
                "correlationId": getattr(request.state, "correlation_id", str(uuid.uuid4())),
            },
        )

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": "HTTP_ERROR",
                "message": str(exc.detail),
                "correlationId": getattr(request.state, "correlation_id", str(uuid.uuid4())),
            },
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"service": service_name, "status": "ok", "timestamp": to_iso(utc_now())}

    @app.get("/metrics")
    def metrics() -> dict[str, Any]:
        bill_latencies = app.state.metrics["bill_creation_latency_ms"]
        avg_bill_latency = round(sum(bill_latencies) / len(bill_latencies), 2) if bill_latencies else 0.0
        return {
            "appointments_created_total": app.state.metrics["appointments_created_total"],
            "bill_creation_latency_ms": avg_bill_latency,
            "payments_failed_total": app.state.metrics["payments_failed_total"],
        }

    return app