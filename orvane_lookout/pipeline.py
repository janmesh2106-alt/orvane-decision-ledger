from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

from .contracts import (
    Action,
    BaselineStats,
    ClauseCitation,
    CostBreakdown,
    DealDraft,
    EvaluatedDeal,
    LookoutSignal,
    PolicySpec,
    ProvenanceRef,
    SCHEMA_VERSION,
    Verdict,
    is_finite_decimal,
    q_pct,
    q_usd,
)
from .critic import ResilientCritic
from .ledger_chain import ChainEntry, SQLiteLedgerChain

REQUIRED_COGS_COMPONENTS = ("variance", "fx_hedge", "rebates", "volume_tier")


class BaselineStore(Protocol):
    def get_baseline(self, tenant_id: str, sku: str) -> BaselineStats: ...


class BudgetLedger(Protocol):
    def reserve(self, tenant_id: str, deal_id: str, amount_usd: Decimal): ...
    def settle(self, reservation_id: str, actual_usd: Decimal) -> None: ...
    def release(self, reservation_id: str) -> None: ...


@dataclass(frozen=True)
class DataCompleteness:
    complete: bool
    missing_fields: tuple[str, ...]


def check_data_completeness(
    draft: DealDraft,
    baseline: BaselineStats,
    cogs_components: dict[str, Decimal | None] | None = None,
    min_baseline_samples: int = 5,
) -> DataCompleteness:
    missing: list[str] = []
    if draft.quantity <= 0:
        missing.append("quantity")
    if not is_finite_decimal(draft.unit_price) or draft.unit_price <= Decimal("0"):
        missing.append("unit_price")
    if not is_finite_decimal(draft.unit_cost) or draft.unit_cost < Decimal("0"):
        missing.append("unit_cost")
    if not is_finite_decimal(baseline.mean_margin_pct) or not is_finite_decimal(baseline.std_margin_pct):
        missing.append("baseline.stats")
    if baseline.sample_size < min_baseline_samples:
        missing.append(f"baseline_samples<{min_baseline_samples}")

    comp_map = cogs_components or {}
    for key in REQUIRED_COGS_COMPONENTS:
        val = comp_map.get(key)
        if not is_finite_decimal(val):
            missing.append(f"cogs.{key}")

    return DataCompleteness(complete=not missing, missing_fields=tuple(missing))


def _evaluate_against_policy(
    draft: DealDraft,
    baseline: BaselineStats,
    policy: PolicySpec,
) -> tuple[Action, Decimal, LookoutSignal, tuple[str, ...]]:
    revenue = Decimal(draft.quantity) * draft.unit_price
    cogs = Decimal(draft.quantity) * draft.unit_cost
    margin_pct = (
        q_pct(((revenue - cogs) / revenue) * Decimal("100"))
        if revenue > Decimal("0")
        else Decimal("-100.00")
    )
    delta = q_pct(margin_pct - baseline.mean_margin_pct)
    denom = baseline.std_margin_pct if baseline.std_margin_pct > Decimal("1.50") else Decimal("1.50")
    z_score = q_pct((margin_pct - baseline.mean_margin_pct) / denom)
    terms_drift = draft.payment_terms_days - baseline.median_terms_days

    contradictions: list[str] = []
    if draft.referenced_margin_pct is not None and is_finite_decimal(draft.referenced_margin_pct):
        if abs(draft.referenced_margin_pct - margin_pct) > policy.claim_mismatch_tolerance_pct:
            contradictions.append(
                f"claim_mismatch:{draft.referenced_margin_pct}%_vs_{margin_pct}%"
            )
    if margin_pct < Decimal("0.00"):
        contradictions.append("negative_gross_margin")

    risk = Decimal("0.00")
    reasons: list[str] = list(contradictions)
    if contradictions:
        risk += Decimal("0.45")
    if margin_pct < policy.min_margin_pct:
        reasons.append(f"margin<{policy.min_margin_pct}%")
        risk += Decimal("0.35")
    if z_score < policy.max_negative_z:
        reasons.append(f"z<{policy.max_negative_z}")
        risk += Decimal("0.30")
    if terms_drift > policy.max_terms_drift_days:
        reasons.append(f"terms_drift>{policy.max_terms_drift_days}d")
        risk += Decimal("0.20")

    risk = min(Decimal("1.00"), risk)
    if contradictions or margin_pct < policy.min_margin_pct or risk >= policy.block_risk_threshold:
        action = Action.BLOCK_ESCALATE
    elif risk >= policy.digest_risk_threshold:
        action = Action.DIGEST_REVIEW
    else:
        action = Action.AUTO_APPROVE

    signal = LookoutSignal(
        margin_pct=margin_pct,
        margin_delta_pct=delta,
        drift_z_score=z_score,
        terms_drift_days=terms_drift,
        contradictions=tuple(contradictions),
    )
    return action, risk, signal, tuple(reasons)


def _verify_quote_pointers(
    citations: tuple[ClauseCitation, ...],
    raw_notes: str,
) -> tuple[ClauseCitation, ...]:
    return tuple(c for c in citations if c.quote and c.quote in raw_notes)


def _hydrate_cached_deal(
    draft: DealDraft,
    baseline_prov: ProvenanceRef,
    entry: ChainEntry,
) -> EvaluatedDeal:
    p = entry.payload
    action = Action(p["action"])
    shadow_raw = p.get("shadow_action")
    signal = LookoutSignal(
        margin_pct=Decimal(p.get("margin_pct", "0.00")),
        margin_delta_pct=Decimal(p.get("margin_delta_pct", "0.00")),
        drift_z_score=Decimal(p.get("drift_z_score", "0.00")),
        terms_drift_days=int(p.get("terms_drift_days", 0)),
        contradictions=tuple(p.get("contradictions", ())),
        degraded_mode=p.get("degraded_mode"),
    )
    verdict = Verdict(
        schema_version=p.get("schema_version", SCHEMA_VERSION),
        policy_version=p.get("policy_version", "cached"),
        policy_hash=p["policy_hash"],
        idempotency_key=entry.idempotency_key,
        deal_id=draft.deal_id,
        action=action,
        risk_score=Decimal(p["risk_score"]),
        signal=signal,
        reasons=tuple(p.get("reasons", ())),
        provenance=(*draft.provenance, baseline_prov),
    )
    costs = CostBreakdown(
        deterministic_usd=Decimal(p.get("deterministic_usd", "0.0000")),
        critic_usd=Decimal(p["critic_usd"]),
    )
    return EvaluatedDeal(
        verdict=verdict,
        costs=costs,
        receipt_hash=entry.entry_hash,
        prev_receipt_hash=entry.prev_hash,
        seq=entry.seq,
        shadow_action=Action(shadow_raw) if shadow_raw else None,
        shadow_policy_hash=p.get("shadow_policy_hash"),
        from_cache=True,
        trace_meta={"tenant_id": draft.tenant_id, "seq": str(entry.seq), "cache": "hit"},
    )


def evaluate_deal_v031(
    draft: DealDraft,
    policy: PolicySpec,
    baselines: BaselineStore,
    budget: BudgetLedger,
    ledger: SQLiteLedgerChain,
    critic: ResilientCritic,
    cogs_components: dict[str, Decimal | None] | None = None,
    min_baseline_samples: int = 5,
    expected_seq: int | None = None,
) -> EvaluatedDeal:
    t0 = time.perf_counter()
    p_hash = policy.policy_hash()
    idem_key = hashlib.sha256(
        f"{draft.tenant_id}:{draft.deal_id}:{draft.payload_hash()}:{p_hash}".encode("utf-8")
    ).hexdigest()

    baseline = baselines.get_baseline(draft.tenant_id, draft.sku)
    cached_entry = ledger.get_by_idempotency_key(draft.tenant_id, "decision", idem_key)
    if cached_entry is not None:
        return _hydrate_cached_deal(draft, baseline.provenance, cached_entry)

    completeness = check_data_completeness(draft, baseline, cogs_components, min_baseline_samples)

    shadow_action: Action | None = None
    shadow_policy_hash: str | None = None
    if policy.shadow_policy is not None:
        shadow_policy_hash = policy.shadow_policy.policy_hash()
        if not completeness.complete:
            shadow_action = Action.ABSTAIN_DATA_GAP
        else:
            shadow_action, _, _, _ = _evaluate_against_policy(draft, baseline, policy.shadow_policy)

    critic_usd = Decimal("0.0000")
    citations: tuple[ClauseCitation, ...] = ()
    degraded: str | None = None

    if not completeness.complete:
        action = Action.ABSTAIN_DATA_GAP
        risk = Decimal("0.50")
        signal = LookoutSignal(
            margin_pct=Decimal("0.00"),
            margin_delta_pct=Decimal("0.00"),
            drift_z_score=Decimal("0.00"),
            terms_drift_days=0,
            contradictions=(),
            degraded_mode="missing_data_abstain",
        )
        reasons = tuple(f"missing:{f}" for f in completeness.missing_fields)
        degraded = "missing_data_abstain"
    else:
        action, risk, signal, reasons = _evaluate_against_policy(draft, baseline, policy)

        if action != Action.AUTO_APPROVE and draft.contract_notes.strip():
            res = budget.reserve(draft.tenant_id, draft.deal_id, policy.per_deal_llm_cap_usd)
            if not getattr(res, "granted", False):
                degraded = f"budget_exhausted:{getattr(res, 'reason', 'denied')}"
            else:
                res_id = getattr(res, "reservation_id", "") or ""
                try:
                    raw_citations, critic_usd, c_deg = critic.review(
                        notes=draft.contract_notes,
                        nda_restricted=draft.nda_restricted,
                        allow_external_llm_for_nda=policy.allow_external_llm_for_nda,
                    )
                    citations = _verify_quote_pointers(raw_citations, draft.contract_notes)
                    degraded = c_deg
                    budget.settle(res_id, critic_usd)
                except Exception:
                    budget.release(res_id)
                    raise

    signal = LookoutSignal(
        margin_pct=signal.margin_pct,
        margin_delta_pct=signal.margin_delta_pct,
        drift_z_score=signal.drift_z_score,
        terms_drift_days=signal.terms_drift_days,
        contradictions=signal.contradictions,
        citations=citations,
        degraded_mode=degraded,
    )
    costs = CostBreakdown(deterministic_usd=Decimal("0.0000"), critic_usd=q_usd(critic_usd))
    prov = (*draft.provenance, baseline.provenance)
    verdict = Verdict(
        schema_version=SCHEMA_VERSION,
        policy_version=policy.version,
        policy_hash=p_hash,
        idempotency_key=idem_key,
        deal_id=draft.deal_id,
        action=action,
        risk_score=risk,
        signal=signal,
        reasons=reasons,
        provenance=prov,
    )

    elapsed_ms = f"{(time.perf_counter() - t0) * 1000:.2f}"
    receipt_payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "policy_version": policy.version,
        "deal_id": draft.deal_id,
        "action": action.value,
        "risk_score": str(risk),
        "margin_pct": str(signal.margin_pct),
        "margin_delta_pct": str(signal.margin_delta_pct),
        "drift_z_score": str(signal.drift_z_score),
        "terms_drift_days": signal.terms_drift_days,
        "contradictions": list(signal.contradictions),
        "reasons": list(reasons),
        "policy_hash": p_hash,
        "shadow_action": shadow_action.value if shadow_action else None,
        "shadow_policy_hash": shadow_policy_hash,
        "deterministic_usd": str(costs.deterministic_usd),
        "critic_usd": str(costs.critic_usd),
        "degraded_mode": degraded,
    }

    entry, _ = ledger.append_atomic(
        tenant_id=draft.tenant_id,
        record_type="decision",
        idempotency_key=idem_key,
        payload=receipt_payload,
        expected_seq=expected_seq,
    )

    return EvaluatedDeal(
        verdict=verdict,
        costs=costs,
        receipt_hash=entry.entry_hash,
        prev_receipt_hash=entry.prev_hash,
        seq=entry.seq,
        shadow_action=shadow_action,
        shadow_policy_hash=shadow_policy_hash,
        from_cache=False,
        trace_meta={
            "tenant_id": draft.tenant_id,
            "seq": str(entry.seq),
            "policy_hash": p_hash[:12],
            "latency_ms": elapsed_ms,
        },
    )