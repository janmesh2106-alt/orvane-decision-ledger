from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Literal

SCHEMA_VERSION = "lookout.v0.3.1"
QUANT_PCT = Decimal("0.01")
QUANT_USD = Decimal("0.0001")


def is_finite_decimal(val: Decimal | None) -> bool:
    if val is None:
        return False
    try:
        return val.is_finite()
    except InvalidOperation:
        return False


def q_pct(val: Decimal) -> Decimal:
    return val.quantize(QUANT_PCT, rounding=ROUND_HALF_UP)


def q_usd(val: Decimal) -> Decimal:
    return val.quantize(QUANT_USD, rounding=ROUND_HALF_UP)


def canonical_hash(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class Action(str, Enum):
    AUTO_APPROVE = "AUTO_APPROVE"
    DIGEST_REVIEW = "DIGEST_REVIEW"
    BLOCK_ESCALATE = "BLOCK_ESCALATE"
    ABSTAIN_DATA_GAP = "ABSTAIN_DATA_GAP"


class OverrideTag(str, Enum):
    TRUE_FP = "true_fp"
    POLICY_GAP = "policy_gap"
    BAD_BASELINE = "bad_baseline"
    STALE_CONTRACT = "stale_contract"


@dataclass(frozen=True)
class PolicySpec:
    policy_id: str
    version: str
    min_margin_pct: Decimal = Decimal("18.00")
    max_negative_z: Decimal = Decimal("-2.00")
    max_terms_drift_days: int = 30
    block_risk_threshold: Decimal = Decimal("0.45")
    digest_risk_threshold: Decimal = Decimal("0.20")
    claim_mismatch_tolerance_pct: Decimal = Decimal("2.00")
    daily_llm_budget_usd: Decimal = Decimal("25.00")
    per_deal_llm_cap_usd: Decimal = Decimal("0.2500")
    allow_external_llm_for_nda: bool = False
    shadow_policy: PolicySpec | None = None

    def policy_hash(self) -> str:
        return canonical_hash(
            {
                "policy_id": self.policy_id,
                "version": self.version,
                "min_margin_pct": str(self.min_margin_pct),
                "max_negative_z": str(self.max_negative_z),
                "max_terms_drift_days": self.max_terms_drift_days,
                "block_risk_threshold": str(self.block_risk_threshold),
                "digest_risk_threshold": str(self.digest_risk_threshold),
                "claim_mismatch_tolerance_pct": str(self.claim_mismatch_tolerance_pct),
                "daily_llm_budget_usd": str(self.daily_llm_budget_usd),
                "per_deal_llm_cap_usd": str(self.per_deal_llm_cap_usd),
                "allow_external_llm_for_nda": self.allow_external_llm_for_nda,
            }
        )


@dataclass(frozen=True)
class ProvenanceRef:
    source_id: str
    source_type: Literal["csv_export", "erp_snapshot", "contract_pdf", "policy_pack"]
    checksum: str
    retrieved_at_iso: str


@dataclass(frozen=True)
class DealDraft:
    tenant_id: str
    deal_id: str
    counterparty: str
    sku: str
    sku_tier: str
    quantity: int
    unit_price: Decimal
    unit_cost: Decimal
    payment_terms_days: int
    nda_restricted: bool = False
    referenced_margin_pct: Decimal | None = None
    contract_notes: str = ""
    provenance: tuple[ProvenanceRef, ...] = ()

    def payload_hash(self) -> str:
        return canonical_hash(
            {
                "tenant_id": self.tenant_id,
                "deal_id": self.deal_id,
                "counterparty": self.counterparty,
                "sku": self.sku,
                "sku_tier": self.sku_tier,
                "quantity": self.quantity,
                "unit_price": str(self.unit_price),
                "unit_cost": str(self.unit_cost),
                "payment_terms_days": self.payment_terms_days,
                "nda_restricted": self.nda_restricted,
                "referenced_margin_pct": str(self.referenced_margin_pct),
                "contract_notes_hash": hashlib.sha256(self.contract_notes.encode("utf-8")).hexdigest(),
                "provenance": [p.checksum for p in self.provenance],
            }
        )


@dataclass(frozen=True)
class BaselineStats:
    tenant_id: str
    sku: str
    mean_margin_pct: Decimal
    std_margin_pct: Decimal
    median_terms_days: int
    sample_size: int
    provenance: ProvenanceRef


@dataclass(frozen=True)
class ClauseCitation:
    clause_id: str
    quote: str
    risk_tag: str
    confidence: Decimal


@dataclass(frozen=True)
class CostBreakdown:
    deterministic_usd: Decimal = Decimal("0.0000")
    critic_usd: Decimal = Decimal("0.0000")

    @property
    def total_usd(self) -> Decimal:
        return q_usd(self.deterministic_usd + self.critic_usd)


@dataclass(frozen=True)
class LookoutSignal:
    margin_pct: Decimal
    margin_delta_pct: Decimal
    drift_z_score: Decimal
    terms_drift_days: int
    contradictions: tuple[str, ...]
    citations: tuple[ClauseCitation, ...] = ()
    degraded_mode: str | None = None


@dataclass(frozen=True)
class Verdict:
    schema_version: str
    policy_version: str
    policy_hash: str
    idempotency_key: str
    deal_id: str
    action: Action
    risk_score: Decimal
    signal: LookoutSignal
    reasons: tuple[str, ...]
    provenance: tuple[ProvenanceRef, ...]


@dataclass(frozen=True)
class EvaluatedDeal:
    verdict: Verdict
    costs: CostBreakdown
    receipt_hash: str
    prev_receipt_hash: str
    seq: int = 0
    shadow_action: Action | None = None
    shadow_policy_hash: str | None = None
    from_cache: bool = False
    trace_meta: dict[str, str] = field(default_factory=dict)
    