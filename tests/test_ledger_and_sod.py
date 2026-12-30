from decimal import Decimal
from types import SimpleNamespace

from orvane_lookout.authority import Action, Principal, verify_override_authority
from orvane_lookout.contracts import BaselineStats, DealDraft, OverrideTag, PolicySpec, ProvenanceRef
from orvane_lookout.critic import ResilientCritic
from orvane_lookout.eval_loop import EvalCase, evaluate_suite
from orvane_lookout.ledger_chain import SQLiteLedgerChain, compute_entry_hash
from orvane_lookout.outbox import ERPOutbox
from orvane_lookout.pipeline import evaluate_deal_v031


class _AllowBudget:
    def reserve(self, tenant_id, deal_id, amount_usd):
        return type("Res", (), {"granted": True, "reservation_id": "r1", "reason": ""})()

    def settle(self, reservation_id, actual_usd):
        pass

    def release(self, reservation_id):
        pass


class _NoopCritic:
    def review_clauses(self, delimited_notes, max_tokens):
        return (), Decimal("0.0000")


class _FixedStore:
    def __init__(self, stats):
        self._stats = stats

    def get_baseline(self, tenant_id, sku):
        return self._stats


def test_sod_and_quorum_on_deescalation():
    owner = Principal("u_rep", "entra_id", frozenset({"sales_vp"}), quota_pool="AMER_ENT")
    peer = Principal("u_peer", "entra_id", frozenset({"finance_approver"}), quota_pool="AMER_ENT")
    ops = Principal("u_ops", "entra_id", frozenset({"deal_desk"}), quota_pool="GLOBAL")
    cfo = Principal("u_cfo", "entra_id", frozenset({"finance_approver"}), quota_pool="CORP")

    assert verify_override_authority(
        owner, "u_rep", "AMER_ENT", Action.BLOCK_ESCALATE, Action.DIGEST_REVIEW, Decimal("100000")
    ).conflict_detected
    assert verify_override_authority(
        peer, "u_rep", "AMER_ENT", Action.BLOCK_ESCALATE, Action.AUTO_APPROVE, Decimal("100000")
    ).conflict_detected
    assert not verify_override_authority(
        ops, "u_rep", "AMER_ENT", Action.BLOCK_ESCALATE, Action.DIGEST_REVIEW, Decimal("100000")
    ).allowed
    assert not verify_override_authority(
        cfo, "u_rep", "AMER_ENT", Action.BLOCK_ESCALATE, Action.DIGEST_REVIEW, Decimal("300000")
    ).allowed
    assert verify_override_authority(
        cfo, "u_rep", "AMER_ENT", Action.BLOCK_ESCALATE, Action.DIGEST_REVIEW, Decimal("300000"), (ops,)
    ).allowed


def test_hash_chain_tamper_and_domain_separation():
    ledger = SQLiteLedgerChain()
    e1, _ = ledger.append_atomic("t_a", "decision", "k1", {"action": "BLOCK_ESCALATE"})
    e2, _ = ledger.append_atomic("t_a", "override", "k2", {"actor": "u_cfo"})
    assert ledger.verify_chain("t_a", "decision") == (True, None)
    assert ledger.verify_chain("t_a", "override") == (True, None)

    h_dec = compute_entry_hash(
        e1.entry_hash,
        {"tenant_id": "t_a", "record_type": "decision", "seq": 2, "idempotency_key": "k2", "payload": {"x": 1}},
    )
    h_ovr = compute_entry_hash(
        e1.entry_hash,
        {"tenant_id": "t_a", "record_type": "override", "seq": 2, "idempotency_key": "k2", "payload": {"x": 1}},
    )
    h_tb = compute_entry_hash(
        e1.entry_hash,
        {"tenant_id": "t_b", "record_type": "decision", "seq": 2, "idempotency_key": "k2", "payload": {"x": 1}},
    )
    assert len({h_dec, h_ovr, h_tb}) == 3

    ledger._conn.execute(
        "UPDATE ledger_entries SET payload_json = ? WHERE tenant_id = ? AND record_type = ? AND seq = ?",
        ('{"actor":"u_attacker"}', "t_a", "override", e2.seq),
    )
    ok, reason = ledger.verify_chain("t_a", "override")
    assert not ok and reason == "tampered_entry_hash_at_seq_1"


def test_shadow_policy_and_abstain_and_cache_replay():
    prov = ProvenanceRef("src", "erp_snapshot", "chk", "2026-12-29T00:00:00Z")
    baseline = BaselineStats("t1", "SKU-1", Decimal("25.00"), Decimal("2.00"), 30, 20, prov)
    shadow = PolicySpec("m", "v2", min_margin_pct=Decimal("24.00"))
    policy = PolicySpec("m", "v1", min_margin_pct=Decimal("18.00"), shadow_policy=shadow)
    ledger = SQLiteLedgerChain()
    critic = ResilientCritic(_NoopCritic())
    store = _FixedStore(baseline)

    complete_draft = DealDraft("t1", "D1", "Co", "SKU-1", "ENT", 10, Decimal("100"), Decimal("79"), 30, provenance=(prov,))
    cogs_ok = {"variance": Decimal("0"), "fx_hedge": Decimal("0"), "rebates": Decimal("0"), "volume_tier": Decimal("0")}

    r1 = evaluate_deal_v031(complete_draft, policy, store, _AllowBudget(), ledger, critic, cogs_ok)
    assert r1.verdict.action == Action.AUTO_APPROVE
    assert r1.shadow_action == Action.BLOCK_ESCALATE

    r1_replay = evaluate_deal_v031(complete_draft, policy, store, _AllowBudget(), ledger, critic, cogs_ok)
    assert r1_replay.from_cache
    assert r1_replay.receipt_hash == r1.receipt_hash

    incomplete_draft = DealDraft("t1", "D2", "Co", "SKU-1", "ENT", 10, Decimal("100"), Decimal("79"), 30, provenance=(prov,))
    r2 = evaluate_deal_v031(incomplete_draft, policy, store, _AllowBudget(), ledger, critic, {"variance": Decimal("0")})
    assert r2.verdict.action == Action.ABSTAIN_DATA_GAP
    assert r2.shadow_action == Action.ABSTAIN_DATA_GAP


def test_eval_suite_false_negative_rates_use_block_denominators():
    prov = ProvenanceRef("src", "erp_snapshot", "chk", "2026-12-29T00:00:00Z")
    blocked_a = DealDraft("t1", "A", "Co", "SKU", "ENT", 1, Decimal("100"), Decimal("90"), 30, provenance=(prov,))
    blocked_b = DealDraft("t1", "B", "Co", "SKU", "MID", 1, Decimal("100"), Decimal("90"), 30, provenance=(prov,))
    approved_a = DealDraft("t1", "C", "Co", "SKU", "ENT", 1, Decimal("100"), Decimal("90"), 30, provenance=(prov,))

    cases = [
        EvalCase(blocked_a, Action.BLOCK_ESCALATE, OverrideTag.TRUE_FP),
        EvalCase(blocked_b, Action.BLOCK_ESCALATE, OverrideTag.POLICY_GAP),
        EvalCase(approved_a, Action.AUTO_APPROVE, OverrideTag.TRUE_FP),
    ]
    results = {
        "A": SimpleNamespace(verdict=SimpleNamespace(action=Action.DIGEST_REVIEW)),
        "B": SimpleNamespace(verdict=SimpleNamespace(action=Action.BLOCK_ESCALATE)),
        "C": SimpleNamespace(verdict=SimpleNamespace(action=Action.AUTO_APPROVE)),
    }

    report = evaluate_suite(cases, results)

    assert report.false_negative_blocks == 1
    assert report.fnr == 0.5
    assert report.override_rate == 0.3333
    assert report.slice_fnr == {"ENT": 1.0, "MID": 0.0}


def test_outbox_retries_to_dead_letter():
    outbox = ERPOutbox(max_attempts=2)
    outbox.enqueue("j1", "t1", "D1", "hash1", "sap", {"ok": False})

    def fail(ctx):
        raise TimeoutError("erp_504")

    s1 = outbox.drain_once(fail, base_backoff_sec=0.0)
    assert s1["retried"] == 1
    s2 = outbox.drain_once(fail, base_backoff_sec=0.0)
    assert s2["dead_lettered"] == 1
    assert len(outbox.list_dead_letters("t1")) == 1