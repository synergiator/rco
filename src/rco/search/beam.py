"""Opt-in deterministic beam search over the PR neighbourhood generator.

Beam search is a heuristic: it makes no claim of optimality or completeness and never touches
the independent upper bound. Only an ``Outcome.PASS`` candidate may become the incumbent;
failed and inconclusive candidates remain available as exploration parents.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from rco.interaction import InteractionGraph
from rco.models import CONCLUSIVE_FAILURES, Evaluation, Outcome, Snapshot, Status
from rco.optimization import (
    DEFAULT_BATCH_SIZE,
    BatchEvaluatorFn,
    BudgetLedger,
    Evaluator,
    Relations,
    checked_evaluator,
    evaluate_batches,
)
from rco.search.neighborhood import (
    DEFAULT_NEIGHBORHOOD_SIZE,
    Proposal,
    canonical_subset,
    generate_neighborhood,
    subset_key,
)

DEFAULT_BEAM_WIDTH = 4
DEFAULT_BEAM_STEPS = 8
DEFAULT_RANDOM_SAMPLES = 16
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
    batch: BatchEvaluatorFn | None = None,
    batch_size: int | None = None,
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
    strategy: str = "beam",
    order: Sequence[str] | None = None,
    samples: int | None = None,
) -> BeamResult:
    """Run the opt-in beam driver, or return a no-op result when disabled.

    ``beam_width`` bounds the retained frontier and ``neighborhood_size`` bounds candidates per
    step and the generator budget per parent. ``max_steps`` bounds retained trace and seen keys.
    """
    if strategy.lower() != "beam":
        return strategy_search(
            strategy,
            ids,
            snapshot=snapshot,
            evaluate=evaluate,
            batch=batch,
            batch_size=batch_size,
            relations=relations,
            interaction=interaction,
            config=config,
            enabled=enabled,
            initial=initial,
            beam_width=beam_width,
            neighborhood_size=neighborhood_size,
            seed=seed,
            max_steps=max_steps,
            order=order,
            samples=samples,
            budget=budget,
            deadline=deadline,
        )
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
    limit_batch = DEFAULT_BATCH_SIZE if batch_size is None else batch_size
    if width < 1:
        raise ValueError("beam_width must be at least 1")
    if neighborhood < 0:
        raise ValueError("neighborhood_size must not be negative")
    if steps < 0:
        raise ValueError("max_steps must not be negative")
    if limit_batch < 1:
        raise ValueError("batch_size must be at least 1")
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
        outcomes = evaluate_batches(
            [proposal.ids for proposal, _ in selected],
            evaluate=checked,
            batch=batch,
            ledger=ledger,
            batch_size=limit_batch,
            result=None,
        )
        by_order = {proposal.ids: (proposal, parent_key) for proposal, parent_key in selected}
        for order, evaluation in outcomes:
            proposal, parent_key = by_order[order]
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




def _strategy_ids(ids: Sequence[str] | None, snapshot: Snapshot | None) -> list[str]:
    if snapshot is not None:
        return list(snapshot.canonical_ids) if ids is None else list(snapshot.canonical(ids))
    if ids is None:
        raise ValueError("search needs candidate ids or a snapshot")
    return list(dict.fromkeys(ids))


def _adopt(incumbent: Evaluation | None, evaluation: Evaluation) -> Evaluation:
    if incumbent is None or len(evaluation.candidate.ordered_ids) > len(
        incumbent.candidate.ordered_ids
    ):
        return evaluation
    return incumbent


def _frontier(kind: str, incumbent: Evaluation | None) -> tuple[BeamNode, ...]:
    if incumbent is None:
        return ()
    node = BeamNode(
        ids=canonical_subset(incumbent.candidate.ordered_ids),
        kind=kind, outcome=incumbent.outcome, evaluation=incumbent,
    )
    return (node,)


def _finish(
    result: BeamResult, ledger: BudgetLedger, trace: list[BeamStep],
    incumbent: Evaluation | None, frontier: tuple[BeamNode, ...],
) -> BeamResult:
    result.incumbent, result.trace, result.frontier = incumbent, tuple(trace), frontier
    result.evaluations = ledger.logical
    result.status = Status.FEASIBLE if incumbent is not None else Status.UNKNOWN
    if ledger.exhausted() and result.stop_reason == "finished":
        result.stop_reason = "deadline" if ledger.deadline_reached() else "budget_exhausted"
    return result


def greedy_search(
    ids: Sequence[str] | None = None, *, snapshot: Snapshot | None = None,
    evaluate: Evaluator | None = None, relations: Relations | None = None,
    initial: Iterable[str] = (), order: Sequence[str] | None = None,
    config: BeamConfig | None = None, enabled: bool | None = None,
    seed: int | None = None, budget: int = 0,
    deadline: Callable[[], bool] | None = None,
) -> BeamResult:
    """Deterministic greedy baseline plus single-PR repair-by-inclusion (no optimality claim)."""
    if not (True if enabled is None else enabled):
        return BeamResult(enabled=False, stop_reason="disabled")
    if evaluate is None:
        raise ValueError("greedy search needs an evaluator when enabled")
    canonical = _strategy_ids(ids, snapshot)
    universe, declared = set(canonical), relations or Relations()
    checked = checked_evaluator(evaluate)
    result = BeamResult(enabled=True, stop_reason="finished")
    ledger = BudgetLedger(limit=budget, deadline=deadline, sink=None)
    trace: list[BeamStep] = []
    accepted = [pr for pr in canonical_subset(initial) if pr in universe]
    incumbent: Evaluation | None = None
    if accepted and not ledger.exhausted():
        evaluation = ledger.submit(checked, tuple(accepted))
        if evaluation is not None and evaluation.passed:
            incumbent = evaluation
        else:
            accepted = []
    walk, depth, improved = (canonical if order is None else list(order)), 0, True
    while improved and not ledger.exhausted():
        improved, evaluated, parent = False, [], subset_key(accepted)
        for pr_id in walk:
            if pr_id in accepted or pr_id not in universe or pr_id in declared.must_exclude:
                continue
            trial = canonical_subset((*accepted, pr_id))
            if not declared.admissible(trial):
                continue
            if ledger.exhausted():
                break
            evaluation = ledger.submit(checked, trial)
            if evaluation is None:
                break
            evaluated.append(subset_key(trial))
            if evaluation.passed:
                accepted, improved = list(trial), True
                incumbent = _adopt(incumbent, evaluation)
        if evaluated:
            trace.append(BeamStep(depth, (parent,), tuple(evaluated), (subset_key(accepted),)))
            depth += 1
    return _finish(result, ledger, trace, incumbent, _frontier("greedy", incumbent))


def random_search(
    ids: Sequence[str] | None = None, *, snapshot: Snapshot | None = None,
    evaluate: Evaluator | None = None, relations: Relations | None = None,
    initial: Iterable[str] = (), config: BeamConfig | None = None,
    enabled: bool | None = None, seed: int | None = None, samples: int | None = None,
    budget: int = 0, deadline: Callable[[], bool] | None = None,
) -> BeamResult:
    """Seeded random-subset baseline for ablation; deterministic for a fixed seed."""
    if not (True if enabled is None else enabled):
        return BeamResult(enabled=False, stop_reason="disabled")
    if evaluate is None:
        raise ValueError("random search needs an evaluator when enabled")
    settings = config or BeamConfig()
    chosen_seed = settings.seed if seed is None else seed
    count = DEFAULT_RANDOM_SAMPLES if samples is None else samples
    if count < 0:
        raise ValueError("samples must not be negative")
    canonical = _strategy_ids(ids, snapshot)
    universe, declared = set(canonical), relations or Relations()
    checked = checked_evaluator(evaluate)
    result = BeamResult(enabled=True, stop_reason="finished")
    ledger = BudgetLedger(limit=budget, deadline=deadline, sink=None)
    trace: list[BeamStep] = []
    seen: set[str] = set()
    incumbent: Evaluation | None = None
    initial_ids = canonical_subset(pr for pr in initial if pr in universe)
    if initial_ids and not ledger.exhausted():
        evaluation = ledger.submit(checked, initial_ids)
        if evaluation is not None:
            key = subset_key(initial_ids)
            seen.add(key)
            if evaluation.passed:
                incumbent = evaluation
            trace.append(BeamStep(0, (), (key,), (key,)))
    rng = random.Random(chosen_seed)
    for sample_index in range(count):
        if ledger.exhausted() or not canonical:
            break
        subset = canonical_subset(rng.sample(canonical, k=rng.randint(1, len(canonical))))
        key = subset_key(subset)
        if key in seen or not declared.admissible(subset):
            continue
        seen.add(key)
        evaluation = ledger.submit(checked, subset)
        if evaluation is None:
            break
        trace.append(BeamStep(sample_index + 1, (), (key,), (key,)))
        if evaluation.passed:
            incumbent = _adopt(incumbent, evaluation)
    return _finish(result, ledger, trace, incumbent, _frontier("random", incumbent))


STRATEGIES = {"beam": beam_search, "greedy": greedy_search, "random": random_search}


def available_strategies() -> tuple[str, ...]:
    return tuple(STRATEGIES)


def strategy_search(
    strategy: str = "beam", ids: Sequence[str] | None = None, *,
    snapshot: Snapshot | None = None, evaluate: Evaluator | None = None,
    batch: BatchEvaluatorFn | None = None, batch_size: int | None = None,
    relations: Relations | None = None, interaction: InteractionGraph | None = None,
    config: BeamConfig | None = None, enabled: bool | None = None,
    initial: Iterable[str] = (), beam_width: int | None = None,
    neighborhood_size: int | None = None, seed: int | None = None,
    max_steps: int | None = None, order: Sequence[str] | None = None,
    samples: int | None = None, budget: int = 0,
    deadline: Callable[[], bool] | None = None,
) -> BeamResult:
    """Select ``beam``, ``greedy`` or ``random`` for ablation runs."""
    name = strategy.lower()
    if name == "beam":
        return beam_search(
            ids, snapshot=snapshot, evaluate=evaluate, batch=batch, batch_size=batch_size,
            relations=relations, interaction=interaction, config=config, enabled=enabled,
            initial=initial, beam_width=beam_width, neighborhood_size=neighborhood_size,
            seed=seed, max_steps=max_steps, budget=budget, deadline=deadline,
        )
    if name == "greedy":
        return greedy_search(
            ids, snapshot=snapshot, evaluate=evaluate, relations=relations,
            initial=initial, order=order, config=config, enabled=enabled, seed=seed,
            budget=budget, deadline=deadline,
        )
    if name == "random":
        return random_search(
            ids, snapshot=snapshot, evaluate=evaluate, relations=relations,
            initial=initial, config=config, enabled=enabled, seed=seed,
            samples=samples, budget=budget, deadline=deadline,
        )
    raise ValueError(f"unknown search strategy: {strategy!r}")


run_strategy = strategy_search
greedy_baseline = greedy_search
random_baseline = random_search
