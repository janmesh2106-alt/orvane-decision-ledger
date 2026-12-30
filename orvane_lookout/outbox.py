from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable


class OutboxStatus(str, Enum):
    PENDING = "PENDING"
    IN_FLIGHT = "IN_FLIGHT"
    SENT = "SENT"
    DEAD_LETTER = "DEAD_LETTER"


@dataclass(frozen=True)
class WritebackContext:
    tenant_id: str
    deal_id: str
    receipt_hash: str
    target_system: str
    payload: dict


@dataclass(frozen=True)
class OutboxJob:
    job_id: str
    tenant_id: str
    deal_id: str
    receipt_hash: str
    target_system: str
    attempts: int
    status: OutboxStatus
    next_attempt_at: float
    last_error: str | None


WritebackFn = Callable[[WritebackContext], None]


class ERPOutbox:
    def __init__(self, db_path: Path | str = ":memory:", max_attempts: int = 3) -> None:
        self.max_attempts = max_attempts
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS erp_outbox (
                    job_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL,
                    deal_id TEXT NOT NULL,
                    receipt_hash TEXT NOT NULL,
                    target_system TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    next_attempt_at REAL NOT NULL DEFAULT 0.0,
                    last_error TEXT
                )
                """
            )

    def enqueue(
        self,
        job_id: str,
        tenant_id: str,
        deal_id: str,
        receipt_hash: str,
        target_system: str,
        payload: dict,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO erp_outbox
                    (job_id, tenant_id, deal_id, receipt_hash, target_system, payload_json, attempts, status, next_attempt_at)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0.0)
                """,
                (
                    job_id,
                    tenant_id,
                    deal_id,
                    receipt_hash,
                    target_system,
                    json.dumps(payload, sort_keys=True, default=str),
                    OutboxStatus.PENDING.value,
                ),
            )

    def drain_once(self, writeback_fn: WritebackFn, base_backoff_sec: float = 0.05) -> dict[str, int]:
        now = time.monotonic()
        stats = {"sent": 0, "retried": 0, "dead_lettered": 0}

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT job_id, tenant_id, deal_id, receipt_hash, target_system, payload_json, attempts
                FROM erp_outbox
                WHERE status = ? AND next_attempt_at <= ?
                ORDER BY rowid ASC
                """,
                (OutboxStatus.PENDING.value, now),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "UPDATE erp_outbox SET status = ? WHERE job_id = ?",
                    (OutboxStatus.IN_FLIGHT.value, row[0]),
                )

        for job_id, tenant_id, deal_id, receipt_hash, target_system, payload_json, attempts in rows:
            next_attempt = int(attempts) + 1
            ctx = WritebackContext(
                tenant_id=tenant_id,
                deal_id=deal_id,
                receipt_hash=receipt_hash,
                target_system=target_system,
                payload=json.loads(payload_json),
            )
            try:
                writeback_fn(ctx)
                with self._lock:
                    self._conn.execute(
                        """
                        UPDATE erp_outbox
                        SET status = ?, attempts = ?, last_error = NULL
                        WHERE job_id = ?
                        """,
                        (OutboxStatus.SENT.value, next_attempt, job_id),
                    )
                stats["sent"] += 1
            except Exception as err:
                err_msg = f"{type(err).__name__}:{err}"
                with self._lock:
                    if next_attempt >= self.max_attempts:
                        self._conn.execute(
                            """
                            UPDATE erp_outbox
                            SET status = ?, attempts = ?, last_error = ?
                            WHERE job_id = ?
                            """,
                            (OutboxStatus.DEAD_LETTER.value, next_attempt, err_msg, job_id),
                        )
                        stats["dead_lettered"] += 1
                    else:
                        backoff_until = time.monotonic() + base_backoff_sec * (2 ** (next_attempt - 1))
                        self._conn.execute(
                            """
                            UPDATE erp_outbox
                            SET status = ?, attempts = ?, next_attempt_at = ?, last_error = ?
                            WHERE job_id = ?
                            """,
                            (OutboxStatus.PENDING.value, next_attempt, backoff_until, err_msg, job_id),
                        )
                        stats["retried"] += 1
        return stats

    def list_dead_letters(self, tenant_id: str) -> list[OutboxJob]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT job_id, tenant_id, deal_id, receipt_hash, target_system, attempts, status, next_attempt_at, last_error
                FROM erp_outbox
                WHERE tenant_id = ? AND status = ?
                """,
                (tenant_id, OutboxStatus.DEAD_LETTER.value),
            ).fetchall()
            return [
                OutboxJob(r[0], r[1], r[2], r[3], r[4], r[5], OutboxStatus(r[6]), r[7], r[8])
                for r in rows
            ]