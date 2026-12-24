"""Opt-in deterministic beam search over the PR neighbourhood generator.

Beam search is a heuristic: it makes no claim of optimality or completeness and never touches
the independent upper bound. Only an ``Outcome.PASS`` candidate may become the incumbent;
failed and inconclusive candidates remain available as exploration parents.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from rco.interaction import InteractionGraph
from rco.models import CONCLUSIVE_FAILURES, Evaluation, Outcome, Snapshot, Status
from rco.optimization import BudgetLedger, Evaluator, Relations, checked_evaluator
from rco.search.neighborhood import (
    DEFAULT_NEIGHBORHOOD_SIZE,
    Proposal,
    canonical_subset,
    generate_neighborhood,
    subset_key,
)

DEFAULT_BEAM_WIDTH = 4
DEFAULT_BEAM_STEPS = 8
_EVIDENCE_PASS_WEIGHT = 1.0
_EVIDENCE_FAILURE_PENALTY = 0.5
_EVIDENCE_CAP = 2.0
_OUTCOME_PASS_BONUS = 1.0
_OUTCOME_CONCLUSIVE_PENALTY = 0.5

@dataclass(frozen=True, slots=True)
class BeamConfig:
    """Explicit opt-in settings. Disabled unless ``enabled`` is true."""
    enabled: bool = False
    beam_width: int = DEFAULT_BEAM_WIDTH
    neighborhood_size: int = DEFAULT_NEIGHBORHOOD_SIZE
    seed: int = 0
    max_steps: int = DEFAULT_BEAM_STEPS
    def __post_init__(self) -> None:
        if self.beam_width < 1:
            raise ValueError("beam_width must be at least 1")
        if self.neighborhood_size < 0:
            raise ValueError("neighborhood_size must not be negative")
        if self.max_steps < 0:
            raise ValueError("max_steps must not be negative")
    @property
    def width(self) -> int:
        return self.beam_width

@dataclass(frozen=True, slots=True)
class BeamNode:
    """One evaluated candidate in the bounded frontier."""
    ids: tuple[str, ...]
    heuristic: float = 0.0
    parent_key: str = ""
    kind: str = ""
    outcome: Outcome | None = None
    evaluation: Evaluation | None = None
    @property
    def key(self) -> str:
        return subset_key(self.ids)
    @property
    def verified(self) -> bool:
        return self.outcome is Outcome.PASS
    @property
    def conclusive_failure(self) -> bool:
        return self.outcome in CONCLUSIVE_FAILURES

@dataclass(frozen=True, slots=True)
class BeamStep:
    """Deterministic record of one bounded expansion step."""
    depth: int
    parents: tuple[str, ...]
    evaluated: tuple[str, ...]
    frontier: tuple[str, ...]

@dataclass(slots=True)
class BeamResult:
    """Beam output with the verified incumbent tracked separately from the frontier."""
    enabled: bool
    status: Status = Status.UNKNOWN
    incumbent: Evaluation | None = None
    frontier: tuple[BeamNode, ...] = ()
    trace: tuple[BeamStep, ...] = ()
    evaluations: int = 0
    stop_reason: str = "disabled"
    @property
    def selected(self) -> tuple[str, ...]:
        return self.incumbent.candidate.ordered_ids if self.incumbent is not None else ()
    @property
    def lower_bound(self) -> int:
        return len(self.selected)
def rank_key(
    ids: Iterable[str], heuristic: float = 0.0, tie_key: str | None = None
) -> tuple[int, float, str]:
    """Stable ranking key: set size, evidence-aware heuristic, then tie key."""
    ordered = canonical_subset(ids)
    key = subset_key(ordered) if tie_key is None else tie_key
    return (-len(ordered), -float(heuristic), key)
def evidence_aware_heuristic(
    ids: Iterable[str],
    *,
    interaction: float = 0.0,
    evidence: dict[str, float] | None = None,
    outcome: Outcome | None = None,
) -> float:
    """Deterministic heuristic over interaction weight and evidence; inconclusive adds zero."""
    score = float(interaction)
    if evidence:
        score += sum(evidence.get(pr_id, 0.0) for pr_id in canonical_subset(ids))
    if outcome is Outcome.PASS:
        score += _OUTCOME_PASS_BONUS
    elif outcome in CONCLUSIVE_FAILURES:
        score -= _OUTCOME_CONCLUSIVE_PENALTY
    return round(score, 6)
def _update_evidence(
    evidence: dict[str, float], ids: tuple[str, ...], outcome: Outcome
) -> None:
    if outcome is Outcome.PASS:
        for pr_id in ids:
            evidence[pr_id] = min(
                _EVIDENCE_CAP, evidence.get(pr_id, 0.0) + _EVIDENCE_PASS_WEIGHT
            )
    elif outcome in CONCLUSIVE_FAILURES:
        for pr_id in ids:
            evidence[pr_id] = max(
                -_EVIDENCE_CAP, evidence.get(pr_id, 0.0) - _EVIDENCE_FAILURE_PENALTY
            )
def beam_search(
    ids: Sequence[str] | None = None,
    *,
    snapshot: Snapshot | None = None,
    evaluate: Evaluator | None = None,
    relations: Relations | None = None,
    interaction: InteractionGraph | None = None,
    config: BeamConfig | None = None,
    enabled: bool | None = None,
    initial: Iterable[str] = (),
    beam_width: int | None = None,
    neighborhood_size: int | None = None,
    seed: int | None = None,
    max_steps: int | None = None,
    budget: int = 0,
    deadline: Callable[[], bool] | None = None,
) -> BeamResult:
    """Run the opt-in beam driver, or return a no-op result when disabled.

    ``beam_width`` bounds the retained frontier and ``neighborhood_size`` bounds candidates per
    step and the generator budget per parent. ``max_steps`` bounds retained trace and seen keys.
    """
    settings = config or BeamConfig()
    active = settings.enabled if enabled is None else enabled
    if not active:
        return BeamResult(enabled=False, stop_reason="disabled")
    width = settings.beam_width if beam_width is None else beam_width
    neighborhood = (
        settings.neighborhood_size if neighborhood_size is None else neighborhood_size
    )
    chosen_seed = settings.seed if seed is None else seed
    steps = settings.max_steps if max_steps is None else max_steps
    if width < 1:
        raise ValueError("beam_width must be at least 1")
    if neighborhood < 0:
        raise ValueError("neighborhood_size must not be negative")
    if steps < 0:
        raise ValueError("max_steps must not be negative")
    if evaluate is None:
        raise ValueError("beam search needs an evaluator when enabled")
    if snapshot is not None:
        canonical = (
            list(snapshot.canonical_ids) if ids is None else list(snapshot.canonical(ids))
        )
    elif ids is None:
        raise ValueError("beam search needs candidate ids or a snapshot")
    else:
        canonical = list(dict.fromkeys(ids))

    declared = relations or Relations()
    checked = checked_evaluator(evaluate)
    result = BeamResult(enabled=True, stop_reason="finished")
    ledger = BudgetLedger(limit=budget, deadline=deadline, sink=None)
    evidence: dict[str, float] = {}
    seen: set[str] = set()
    frontier: tuple[BeamNode, ...] = (
        BeamNode(ids=canonical_subset(initial), kind="initial"),
    )
    trace: list[BeamStep] = []

    for depth in range(steps):
        if ledger.exhausted() or not frontier or neighborhood == 0:
            if ledger.exhausted():
                result.stop_reason = (
                    "deadline" if ledger.deadline_reached() else "budget_exhausted"
                )
            break
        parents = tuple(node.key for node in frontier)
        proposals: dict[str, tuple[Proposal, str]] = {}
        for parent in frontier:
            for proposal in generate_neighborhood(
                parent.ids,
                canonical,
                relations=declared,
                interaction=interaction,
                seed=chosen_seed,
                budget=neighborhood,
                deadline=deadline,
            ):
                if proposal.key not in seen and proposal.key not in proposals:
                    proposals[proposal.key] = (proposal, parent.key)
        selected = sorted(
            proposals.values(),
            key=lambda item: rank_key(
                item[0].ids,
                evidence_aware_heuristic(
                    item[0].ids, interaction=item[0].score, evidence=evidence
                ),
            ),
        )[:neighborhood]
        nodes: list[BeamNode] = []
        evaluated_keys: list[str] = []
        for proposal, parent_key in selected:
            if ledger.exhausted():
                result.stop_reason = (
                    "deadline" if ledger.deadline_reached() else "budget_exhausted"
                )
                break
            evaluation = ledger.submit(checked, proposal.ids)
            if evaluation is None:
                break
            seen.add(proposal.key)
            evaluated_keys.append(proposal.key)
            heuristic = evidence_aware_heuristic(
                proposal.ids,
                interaction=proposal.score,
                evidence=evidence,
                outcome=evaluation.outcome,
            )
            nodes.append(
                BeamNode(
                    ids=proposal.ids,
                    heuristic=heuristic,
                    parent_key=parent_key,
                    kind=proposal.kind,
                    outcome=evaluation.outcome,
                    evaluation=evaluation,
                )
            )
            _update_evidence(evidence, proposal.ids, evaluation.outcome)
            if evaluation.passed:
                current = (
                    len(result.incumbent.candidate.ordered_ids)
                    if result.incumbent is not None
                    else 0
                )
                if len(proposal.ids) > current:
                    result.incumbent = evaluation
        nodes.sort(key=lambda node: rank_key(node.ids, node.heuristic))
        frontier = tuple(nodes[:width])
        trace.append(
            BeamStep(
                depth=depth,
                parents=parents,
                evaluated=tuple(evaluated_keys),
                frontier=tuple(node.key for node in frontier),
            )
        )
        if ledger.exhausted():
            result.stop_reason = "deadline" if ledger.deadline_reached() else "budget_exhausted"
            break

    result.frontier = frontier
    result.trace = tuple(trace)
    result.evaluations = ledger.logical
    result.status = Status.FEASIBLE if result.incumbent is not None else Status.UNKNOWN
    return result
