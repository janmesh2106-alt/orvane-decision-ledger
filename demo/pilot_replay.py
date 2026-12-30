from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal

from orvane_lookout.contracts import (
    BaselineStats,
    ClauseCitation,
    DealDraft,
    PolicySpec,
    ProvenanceRef,
)
from orvane_lookout.critic import ResilientCritic
from orvane_lookout.ledger_chain import SQLiteLedgerChain
from orvane_lookout.outbox import ERPOutbox
from orvane_lookout.pipeline import evaluate_deal_v031


@dataclass(frozen=True)
class Reservation:
    granted: bool
    reservation_id: str | None
    reason: str = ""


class InMemoryBudget:
    def __init__(self, daily_cap: Decimal) -> None:
        self.remaining = daily_cap

    def reserve(self, tenant_id: str, deal_id: str, amount_usd: Decimal) -> Reservation:
        if self.remaining < amount_usd:
            return Reservation(False, None, "daily_cap_reached")
        self.remaining -= amount_usd
        return Reservation(True, f"res-{deal_id}", "")

    def settle(self, reservation_id: str, actual_usd: Decimal) -> None:
        pass

    def release(self, reservation_id: str) -> None:
        pass


class StaticBaselineStore:
    def __init__(self, stats: BaselineStats) -> None:
        self._stats = stats

    def get_baseline(self, tenant_id: str, sku: str) -> BaselineStats:
        return self._stats


class StubCritic:
    def review_clauses(self, delimited_notes: str, max_tokens: int):
        quote = "Net 30 invoice terms apply."
        if quote in delimited_notes:
            return (
                (ClauseCitation("C-1", quote, "payment_terms", Decimal("0.91")),),
                Decimal("0.0040"),
            )
        return (), Decimal("0.0010")


def is_holdout(deal_id: str, holdout_pct: int = 15) -> bool:
    digest = hashlib.sha256(deal_id.encode("utf-8")).hexdigest()
    return (int(digest[:8], 16) % 100) < holdout_pct


def main() -> None:
    prov = ProvenanceRef("erp-q4", "erp_snapshot", "sha256:abc", "2026-12-29T00:00:00Z")
    baseline = BaselineStats("orvane_pilot", "SKU-1", Decimal("24.00"), Decimal("2.50"), 30, 40, prov)
    shadow = PolicySpec("margin", "v2.0", min_margin_pct=Decimal("22.00"), max_negative_z=Decimal("-1.50"))
    active = PolicySpec("margin", "v1.0", min_margin_pct=Decimal("18.00"), shadow_policy=shadow)

    ledger = SQLiteLedgerChain()
    outbox = ERPOutbox()
    budget = InMemoryBudget(Decimal("5.00"))
    critic = ResilientCritic(StubCritic())
    store = StaticBaselineStore(baseline)

    deals = [
        DealDraft("orvane_pilot", "D-001", "Acme", "SKU-1", "ENT", 10, Decimal("100"), Decimal("95"), 30, provenance=(prov,)),
        DealDraft("orvane_pilot", "D-002", "Globex", "SKU-1", "MID", 5, Decimal("100"), Decimal("78"), 60, contract_notes="Net 30 invoice terms apply.", provenance=(prov,)),
    ]
    cogs = {"variance": Decimal("0.0"), "fx_hedge": Decimal("0.0"), "rebates": Decimal("0.0"), "volume_tier": Decimal("0.0")}

    for d in deals:
        res = evaluate_deal_v031(d, active, store, budget, ledger, critic, cogs_components=cogs)
        cohort = "HOLDOUT" if is_holdout(d.deal_id) else "ACTIVE"
        print(
            f"{d.deal_id} [{cohort}] -> {res.verdict.action.value} "
            f"(shadow={res.shadow_action.value if res.shadow_action else None}, "
            f"cost=${res.costs.total_usd}, hash={res.receipt_hash[:12]})"
        )
        outbox.enqueue(f"wb-{d.deal_id}", d.tenant_id, d.deal_id, res.receipt_hash, "sap", {"action": res.verdict.action.value})

    outbox.drain_once(lambda ctx: None)
    ok, err = ledger.verify_chain("orvane_pilot", "decision")
    print(f"Chain verified: {ok} ({err})")


if __name__ == "__main__":
    main()