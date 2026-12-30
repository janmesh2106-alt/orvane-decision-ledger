from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GENESIS_HASH = "0" * 64


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def compute_entry_hash(prev_hash: str, envelope: dict[str, Any]) -> str:
    preimage = f"{prev_hash}:{canonical_json(envelope)}".encode("utf-8")
    return hashlib.sha256(preimage).hexdigest()


@dataclass(frozen=True)
class ChainEntry:
    tenant_id: str
    record_type: str
    seq: int
    idempotency_key: str
    prev_hash: str
    entry_hash: str
    payload: dict[str, Any]


class SQLiteLedgerChain:
    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=FULL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    tenant_id TEXT NOT NULL,
                    record_type TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, record_type, seq),
                    UNIQUE (tenant_id, record_type, idempotency_key)
                )
                """
            )

    def get_by_idempotency_key(
        self, tenant_id: str, record_type: str, idempotency_key: str
    ) -> ChainEntry | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT tenant_id, record_type, seq, idempotency_key, prev_hash, entry_hash, payload_json
                FROM ledger_entries
                WHERE tenant_id = ? AND record_type = ? AND idempotency_key = ?
                """,
                (tenant_id, record_type, idempotency_key),
            ).fetchone()
            if row is None:
                return None
            return ChainEntry(*row[:6], json.loads(row[6]))

    def append_atomic(
        self,
        tenant_id: str,
        record_type: str,
        idempotency_key: str,
        payload: dict[str, Any],
        expected_seq: int | None = None,
    ) -> tuple[ChainEntry, bool]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.get_by_idempotency_key(tenant_id, record_type, idempotency_key)
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return existing, False

                last = self._conn.execute(
                    """
                    SELECT seq, entry_hash FROM ledger_entries
                    WHERE tenant_id = ? AND record_type = ?
                    ORDER BY seq DESC LIMIT 1
                    """,
                    (tenant_id, record_type),
                ).fetchone()

                next_seq = 1 if last is None else int(last[0]) + 1
                if expected_seq is not None and next_seq != expected_seq:
                    raise RuntimeError(
                        f"out_of_order_write: expected seq={expected_seq}, got next_seq={next_seq}"
                    )

                prev_hash = GENESIS_HASH if last is None else str(last[1])
                envelope = {
                    "tenant_id": tenant_id,
                    "record_type": record_type,
                    "seq": next_seq,
                    "idempotency_key": idempotency_key,
                    "payload": payload,
                }
                entry_hash = compute_entry_hash(prev_hash, envelope)

                self._conn.execute(
                    """
                    INSERT INTO ledger_entries
                        (tenant_id, record_type, seq, idempotency_key, prev_hash, entry_hash, payload_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        tenant_id,
                        record_type,
                        next_seq,
                        idempotency_key,
                        prev_hash,
                        entry_hash,
                        canonical_json(payload),
                    ),
                )
                self._conn.execute("COMMIT")
                return (
                    ChainEntry(
                        tenant_id=tenant_id,
                        record_type=record_type,
                        seq=next_seq,
                        idempotency_key=idempotency_key,
                        prev_hash=prev_hash,
                        entry_hash=entry_hash,
                        payload=payload,
                    ),
                    True,
                )
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def verify_chain(self, tenant_id: str, record_type: str) -> tuple[bool, str | None]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, idempotency_key, prev_hash, entry_hash, payload_json
                FROM ledger_entries
                WHERE tenant_id = ? AND record_type = ?
                ORDER BY seq ASC
                """,
                (tenant_id, record_type),
            ).fetchall()

            expected_prev = GENESIS_HASH
            for seq, idem_key, prev_hash, entry_hash, payload_json in rows:
                if prev_hash != expected_prev:
                    return False, f"broken_prev_hash_at_seq_{seq}"
                payload = json.loads(payload_json)
                envelope = {
                    "tenant_id": tenant_id,
                    "record_type": record_type,
                    "seq": seq,
                    "idempotency_key": idem_key,
                    "payload": payload,
                }
                recomputed = compute_entry_hash(prev_hash, envelope)
                if recomputed != entry_hash:
                    return False, f"tampered_entry_hash_at_seq_{seq}"
                expected_prev = entry_hash
            return True, None