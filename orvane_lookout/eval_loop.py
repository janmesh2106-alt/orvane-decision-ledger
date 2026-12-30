from __future__ import annotations

from dataclasses import dataclass

from .contracts import Action, DealDraft, EvaluatedDeal, OverrideTag


@dataclass(frozen=True)
class EvalCase:
    draft: DealDraft
    expected_action: Action
    approved_tag: OverrideTag | None


@dataclass(frozen=True)
class EvalReport:
    total: int
    false_negative_blocks: int
    fnr: float
    override_rate: float
    slice_fnr: dict[str, float]


def evaluate_suite(cases: list[EvalCase], results: dict[str, EvaluatedDeal]) -> EvalReport:
    curated = [c for c in cases if c.approved_tag is not None]
    if not curated:
        return EvalReport(0, 0, 0.0, 0.0, {})

    fn_blocks = 0
    block_cases = 0
    overrides = 0
    by_tier: dict[str, list[int]] = {}

    for c in curated:
        got = results[c.draft.deal_id].verdict.action
        if got != c.expected_action:
            overrides += 1
        missed_block = c.expected_action == Action.BLOCK_ESCALATE and got != Action.BLOCK_ESCALATE
        if missed_block:
            fn_blocks += 1
        if c.expected_action == Action.BLOCK_ESCALATE:
            block_cases += 1
        counts = by_tier.setdefault(c.draft.sku_tier, [0, 0])
        if c.expected_action == Action.BLOCK_ESCALATE:
            counts[0] += 1
            if missed_block:
                counts[1] += 1

    slice_fnr = {
        tier: round(missed / positives, 4) if positives else 0.0
        for tier, (positives, missed) in by_tier.items()
    }
    return EvalReport(
        total=len(curated),
        false_negative_blocks=fn_blocks,
        fnr=round(fn_blocks / block_cases, 4) if block_cases else 0.0,
        override_rate=round(overrides / len(curated), 4),
        slice_fnr=slice_fnr,
    )
