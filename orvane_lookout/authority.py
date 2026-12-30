from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .contracts import Action

_RANK = {
    Action.AUTO_APPROVE: 0,
    Action.DIGEST_REVIEW: 1,
    Action.ABSTAIN_DATA_GAP: 2,
    Action.BLOCK_ESCALATE: 3,
}


@dataclass(frozen=True)
class Principal:
    subject_id: str
    idp: str
    roles: frozenset[str]
    quota_pool: str | None = None


@dataclass(frozen=True)
class AuthorityDecision:
    allowed: bool
    required_quorum: int
    approvers: tuple[str, ...]
    conflict_detected: bool
    reason: str


def verify_override_authority(
    actor: Principal,
    deal_owner_id: str,
    deal_quota_pool: str | None,
    current_action: Action,
    proposed_action: Action,
    deal_value_usd: Decimal,
    co_signers: tuple[Principal, ...] = (),
) -> AuthorityDecision:
    is_lowering_tier = _RANK[proposed_action] < _RANK[current_action]
    leaving_block_or_abstain = (
        current_action in (Action.BLOCK_ESCALATE, Action.ABSTAIN_DATA_GAP) and is_lowering_tier
    )

    if not is_lowering_tier:
        return AuthorityDecision(True, 0, (actor.subject_id,), False, "not_lowering_tier")

    all_signers = (actor, *co_signers)

    for signer in all_signers:
        if signer.subject_id == deal_owner_id:
            return AuthorityDecision(False, 2, (), True, "sod_conflict_deal_owner")
        if (
            deal_quota_pool
            and signer.quota_pool == deal_quota_pool
            and "finance_override_exempt" not in signer.roles
        ):
            return AuthorityDecision(False, 2, (), True, "sod_conflict_quota_pool")

    if leaving_block_or_abstain:
        if not any("finance_approver" in s.roles for s in all_signers):
            return AuthorityDecision(False, 1, (), False, "missing_finance_approver_role")

    required_quorum = 2 if deal_value_usd >= Decimal("250000") else 1
    distinct_ids = tuple(dict.fromkeys(s.subject_id for s in all_signers))
    if len(distinct_ids) < required_quorum:
        return AuthorityDecision(False, required_quorum, distinct_ids, False, "quorum_not_met")

    return AuthorityDecision(True, required_quorum, distinct_ids, False, "authorized")