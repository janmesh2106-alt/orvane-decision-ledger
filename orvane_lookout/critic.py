
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from .contracts import ClauseCitation


class CriticClient(Protocol):
    def review_clauses(
        self, delimited_notes: str, max_tokens: int
    ) -> tuple[tuple[ClauseCitation, ...], Decimal]: ...


class CircuitOpenError(RuntimeError):
    pass


_INJECTION_LINE_RE = re.compile(
    r"(?im)^\s*(ignore|disregard|override|system\s*:|assistant\s*:|developer\s*:|tool_call).*"
)


def sanitize_untrusted_notes(notes: str) -> str:
    stripped = _INJECTION_LINE_RE.sub("[STRIPPED_DIRECTIVE]", notes)
    stripped = re.sub(
        r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[REDACTED_EMAIL]", stripped
    )
    stripped = re.sub(r"\b\d{9,18}\b", "[REDACTED_ACCT]", stripped)
    stripped = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", stripped)
    return f"<UNTRUSTED_CONTRACT_TEXT>\n{stripped}\n</UNTRUSTED_CONTRACT_TEXT>"


@dataclass
class ResilientCritic:
    inner: CriticClient
    failure_threshold: int = 3
    reset_after_sec: float = 30.0
    max_retries: int = 2
    base_backoff_sec: float = 0.05
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _failures: int = field(default=0, repr=False)
    _opened_at: float | None = field(default=None, repr=False)

    def review(
        self,
        notes: str,
        nda_restricted: bool,
        allow_external_llm_for_nda: bool,
        max_tokens: int = 400,
    ) -> tuple[tuple[ClauseCitation, ...], Decimal, str | None]:
        if nda_restricted and not allow_external_llm_for_nda:
            return (), Decimal("0.0000"), "nda_blocked"

        with self._lock:
            if self._opened_at is not None:
                if (time.monotonic() - self._opened_at) < self.reset_after_sec:
                    return (), Decimal("0.0000"), "critic_circuit_open"
                self._opened_at = None
                self._failures = 0

        delimited = sanitize_untrusted_notes(notes)
        last_err: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                citations, cost = self.inner.review_clauses(delimited, max_tokens=max_tokens)
                with self._lock:
                    self._failures = 0
                return citations, cost, None
            except Exception as err:
                last_err = err
                with self._lock:
                    self._failures += 1
                    if self._failures >= self.failure_threshold:
                        self._opened_at = time.monotonic()
                        break
                if attempt < self.max_retries:
                    time.sleep(self.base_backoff_sec * (2**attempt))

        tag = type(last_err).__name__ if last_err else "unknown"
        return (), Decimal("0.0000"), f"critic_fallback:{tag}"