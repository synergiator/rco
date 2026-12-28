"""Optimizers: greedy baselines, scoped exact search, and budgeted adaptive search.

The central correctness rule of this module: infeasibility is **not** monotone. A failing
subset tells you about that subset only. Nothing here prunes a superset from a failing subset,
and nothing treats a timeout, flake or infrastructure error as evidence.

Search and verification are kept separate: an evaluator is injected, so every algorithm below
is testable against an in-memory oracle.
"""

from __future__ import annotations

import heapq
import itertools
import math
import random
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from rco.config import BoundSource, OrderingPolicy, RunConfig, SearchMode, SolverConfig
from rco.errors import CheckpointError, ConfigError
from rco.models import (
    Candidate,
    Evaluation,
    Outcome,
    Snapshot,
    Status,
)
from rco.profiling import timed
from rco.solver import (
    FailureObservation,
    certified_upper_bound,
    classify_failures,
    propose_selection,
)

#: Signature of the expensive black-box oracle: ordered candidate -> evaluation.
Evaluator = Callable[[tuple[str, ...]], Evaluation]
#: Deterministic batch form: results come back in submission order, never completion order.
BatchEvaluatorFn = Callable[[list[tuple[str, ...]]], list[Evaluation]]
#: Bound on one parallel submission; combinatorial levels are chunked, never sent whole.
DEFAULT_BATCH_SIZE = 4


@dataclass(slots=True)
class BudgetLedger:
    """The single place a search evaluation is reserved, spent and counted.

    One logical evaluation is reserved for every *attempted* ordered candidate, before the
    evaluator is called. That includes a candidate answered from the evidence cache and one
    replayed from a checkpoint: both are steps the search took, and the budget bounds how far
    the search goes rather than how many commands it executed. The ledger also keeps the
    separate quantities that a single counter would conflate:

    - ``logical`` -- reservations, including cache hits and replays (the budgeted quantity);
    - ``physical`` -- calls that actually executed the evaluator;
    - ``cache_hits`` -- outcomes answered from the persisted evidence cache;
    - ``replays`` -- outcomes answered from a checkpoint instead of being evaluated again.

    ``limit == 0`` means unbounded. A deadline is checked before every reservation; once it
    fires no further evaluation is submitted. A batch that was already submitted is allowed to
    complete (bounded in-flight work) because neither the budget nor the deadline can stop a
    call that has started.
    """

    limit: int = 0
    deadline: Callable[[], bool] | None = None
    sink: SearchResult | None = None
    logical: int = 0
    physical: int = 0
    cache_hits: int = 0
    replays: int = 0
    _replayed_next: bool = False

    def deadline_reached(self) -> bool:
        return bool(self.deadline is not None and self.deadline())

    def remaining(self) -> int | None:
        """Reservations left, or ``None`` when the budget is unbounded."""
        if not self.limit:
            return None
        return max(self.limit - self.logical, 0)

    def exhausted(self) -> bool:
        if self.deadline_reached():
            return True
        return bool(self.limit and self.logical >= self.limit)

    def try_reserve(self) -> bool:
        """Reserve one logical evaluation, or return ``False`` if none is available."""
        if self.exhausted():
            return False
        self.logical += 1
        return True

    def reserve_batch(self, count: int) -> int:
        """Reserve up to ``count`` evaluations; returns how many were granted.

        A batch larger than the remaining budget is truncated to the remaining slots before
        anything is submitted. Unvisited orders are never submitted and never treated as
        failures.
        """
        if count <= 0 or self.deadline_reached():
            return 0
        granted = count
        if self.limit:
            granted = min(count, max(self.limit - self.logical, 0))
        self.logical += granted
        return granted

    def mark_replayed(self) -> None:
        """Mark that the next recorded outcome was answered from a checkpoint."""
        self._replayed_next = True

    def record(self, evaluation: Evaluation) -> None:
        if self._replayed_next:
            self._replayed_next = False
            self.replays += 1
        elif evaluation.from_cache:
            self.cache_hits += 1
        else:
            self.physical += 1
        self._publish()

    def submit(self, evaluate: Evaluator, order: tuple[str, ...]) -> Evaluation | None:
        """Reserve one evaluation, run it, record the outcome; ``None`` when no budget."""
        if not self.try_reserve():
            return None
        evaluation = evaluate(order)
        self.record(evaluation)
        return evaluation

    def _publish(self) -> None:
        if self.sink is None:
            return
        self.sink.evaluations = self.logical
        self.sink.physical_evaluations = self.physical
        self.sink.cache_hits = self.cache_hits
        self.sink.replayed = self.replays


# --------------------------------------------------------------------------------------
# Checkpointed progress
# --------------------------------------------------------------------------------------


CHECKPOINT_SCHEMA_VERSION = 2


@dataclass(slots=True)
class SearchProgress:
    """Where a budget-limited search stopped, sufficient to continue it exactly.

    The unit of progress is the *observation*: one evaluated ordered candidate and its outcome.
    That choice is what makes a resume exact rather than approximate. The search is
    deterministic given (snapshot, configuration, observations) -- no wall clock, no thread
    completion order, no iteration over unordered collections -- so replaying the recorded
    observations and continuing produces the same result as one uninterrupted run.

    Recording proposals instead would not work: a proposal is derived *from* the observations,
    and the whole-set probe, delta debugging and the greedy steps all consume budget, so the
    proposal sequence alone cannot reconstruct which evaluations were spent.

    ``observations`` holds ``(ordered_ids, outcome, from_cache)`` triples.
    """

    #: Step the run stopped at, or was about to start. Descriptive only: replay does not branch
    #: on it, and it exists so a report or a test can say where a run ran out of budget.
    phase: str = ""
    observations: list[tuple[tuple[str, ...], str, bool]] = field(default_factory=list)
    evaluations_spent: int = 0
    lower_bound: int = 0
    upper_bound: int = 0
    #: How many evaluations this run inherited from an earlier checkpoint. Informational: replay
    #: is bounded by the observation list, so a value here cannot cause work to be re-done.
    resumed_from: int = 0
    schema_version: int = CHECKPOINT_SCHEMA_VERSION
    environment_digest: str = ""
    journal: list[dict[str, Any]] = field(default_factory=list)
    replay_cursor: int = 0
    frontier: dict[str, Any] = field(default_factory=dict)
    stop_reason: str = ""
    persist: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "environment_digest": self.environment_digest,
            "phase": self.phase,
            "observations": [
                {"order": list(order), "outcome": outcome, "from_cache": from_cache}
                for order, outcome, from_cache in self.observations
            ],
            "journal": [dict(entry) for entry in self.journal],
            "replay_cursor": self.replay_cursor,
            "frontier": dict(self.frontier),
            "stop_reason": self.stop_reason,
            "evaluations_spent": self.evaluations_spent,
            "lower_bound": self.lower_bound,
            "upper_bound": self.upper_bound,
            "resumed_from": self.resumed_from,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> SearchProgress:
        version = int(payload.get("schema_version", 1))
        if version > CHECKPOINT_SCHEMA_VERSION:
            raise CheckpointError(
                f"checkpoint schema version {version} is newer than supported "
                f"{CHECKPOINT_SCHEMA_VERSION}; start a new isolated run (--new-run).")
        return cls(
            phase=payload.get("phase", ""),
            observations=[
                (tuple(item["order"]), item["outcome"], bool(item.get("from_cache", False)))
                for item in payload.get("observations", ())
            ],
            evaluations_spent=payload.get("evaluations_spent", 0),
            lower_bound=payload.get("lower_bound", 0),
            upper_bound=payload.get("upper_bound", 0),
            resumed_from=payload.get("resumed_from", 0),
            schema_version=version,
            environment_digest=payload.get("environment_digest", ""),
            journal=[dict(entry) for entry in payload.get("journal", ())],
            replay_cursor=int(payload.get("replay_cursor", 0)),
            frontier=dict(payload.get("frontier", {})),
            stop_reason=payload.get("stop_reason", ""),
        )

    def mark_frontier(self, *, pending: bool, next_order: list[str] | None = None) -> None:
        self.frontier = {"phase": self.phase, "replay_cursor": self.replay_cursor,
                         "pending": pending, "next_order": next_order}


# --------------------------------------------------------------------------------------
# Declared relations and bounds
# --------------------------------------------------------------------------------------


def _find_dependency_cycles(
    dependencies: Sequence[tuple[str, str]],
    ids: Sequence[str] | None = None,
) -> tuple[tuple[str, ...], ...]:
    """Deterministically report cycles among declared ``(dependent, support)`` edges only."""
    universe = set(ids) if ids is not None else None
    adjacency: dict[str, set[str]] = {}
    for dependent, support in dependencies:
        if universe is None or (dependent in universe and support in universe):
            adjacency.setdefault(support, set()).add(dependent)
            adjacency.setdefault(dependent, set())
    color: dict[str, int] = {}
    cycles: set[tuple[str, ...]] = set()
    for start in sorted(adjacency):
        if color.get(start, 0):
            continue
        path, position = [start], {start: 0}
        color[start] = 1
        stack = [(start, iter(sorted(adjacency[start])))]
        while stack:
            node, successors = stack[-1]
            nxt = next(successors, None)
            if nxt is None:
                stack.pop()
                path.pop()
                position.pop(node, None)
                color[node] = 2
            elif color.get(nxt, 0) == 0:
                color[nxt] = 1
                position[nxt] = len(path)
                path.append(nxt)
                stack.append((nxt, iter(sorted(adjacency[nxt]))))
            elif color[nxt] == 1:
                cycle = path[position[nxt] :]
                first = min(range(len(cycle)), key=cycle.__getitem__)
                cycles.add(tuple(cycle[first:]) + tuple(cycle[:first]))
    return tuple(sorted(cycles))


def _cycle_diagnostics(cycles: Sequence[Sequence[str]]) -> str:
    rendered = [" -> ".join((*cycle, cycle[0])) for cycle in cycles]
    return "dependency cycle in declared depends_on relations: " + "; ".join(rendered)


def stable_topological_order(
    ids: Sequence[str],
    dependencies: Sequence[tuple[str, str]],
    *,
    tie_break: Sequence[str] | None = None,
) -> tuple[str, ...]:
    """Deterministic topological order honouring declared dependencies; ``tie_break`` only ranks."""
    selected = list(dict.fromkeys(ids))
    if not selected:
        return ()
    selected_set = set(selected)
    edges = [
        (dependent, support)
        for dependent, support in dependencies
        if dependent in selected_set and support in selected_set
    ]
    cycles = _find_dependency_cycles(edges, selected)
    if cycles:
        raise ConfigError(_cycle_diagnostics(cycles))
    priority = list(tie_break) if tie_break is not None else selected
    rank = {pr_id: index for index, pr_id in enumerate(priority)}
    fallback = len(priority)

    def key(pr_id: str) -> tuple[int, str]:
        return (rank.get(pr_id, fallback), pr_id)

    prerequisites: dict[str, set[str]] = {pr_id: set() for pr_id in selected}
    dependents: dict[str, set[str]] = {pr_id: set() for pr_id in selected}
    for dependent, support in edges:
        prerequisites[dependent].add(support)
        dependents[support].add(dependent)
    ready = [(key(pr_id), pr_id) for pr_id in selected if not prerequisites[pr_id]]
    heapq.heapify(ready)
    ordered: list[str] = []
    while ready:
        _, pr_id = heapq.heappop(ready)
        ordered.append(pr_id)
        for dependent in sorted(dependents[pr_id]):
            prerequisites[dependent].discard(pr_id)
            if not prerequisites[dependent]:
                heapq.heappush(ready, (key(dependent), dependent))
    if len(ordered) != len(selected):  # pragma: no cover - cycles were checked above
        raise ConfigError(_cycle_diagnostics(_find_dependency_cycles(edges, selected)))
    return tuple(ordered)


@dataclass(frozen=True, slots=True)
class Relations:
    """Constraints that are part of the declared problem, not search heuristics."""

    must_include: frozenset[str] = frozenset()
    must_exclude: frozenset[str] = frozenset()
    incompatible: tuple[tuple[str, str], ...] = ()
    dependencies: tuple[tuple[str, str], ...] = ()
    groups: tuple[tuple[str, ...], ...] = ()

    @classmethod
    def from_config(cls, relations: Sequence[dict[str, Any]], known: Iterable[str]) -> Relations:
        known_set = set(known)
        include: set[str] = set()
        exclude: set[str] = set()
        incompatible: list[tuple[str, str]] = []
        dependencies: list[tuple[str, str]] = []
        groups: list[tuple[str, ...]] = []
        for relation in relations:
            kind = str(relation.get("kind", "")).lower()
            ids = [str(item) for item in relation.get("prs", ())]
            if kind == "must_include":
                include.update(item for item in ids if item in known_set)
            elif kind == "must_exclude":
                exclude.update(item for item in ids if item in known_set)
            elif kind == "incompatible" and len(ids) == 2:
                if all(item in known_set for item in ids):
                    incompatible.append((ids[0], ids[1]))
            elif kind == "depends_on" and len(ids) == 2:
                if all(item in known_set for item in ids):
                    dependencies.append((ids[0], ids[1]))
            elif kind == "group" and len(ids) >= 2 and all(item in known_set for item in ids):
                groups.append(tuple(ids))
        if include & exclude:
            raise ValueError(
                f"contradictory relations: {sorted(include & exclude)} both included and excluded"
            )
        return cls(
            must_include=frozenset(include),
            must_exclude=frozenset(exclude),
            incompatible=tuple(incompatible),
            dependencies=tuple(dependencies),
            groups=tuple(groups),
        )

    def admissible(self, ids: Iterable[str]) -> bool:
        chosen = set(ids)
        if self.must_exclude & chosen:
            return False
        if not self.must_include <= chosen:
            return False
        for left, right in self.incompatible:
            if left in chosen and right in chosen:
                return False
        for dependent, support in self.dependencies:
            if dependent in chosen and support not in chosen:
                return False
        for group in self.groups:
            size = len(chosen & set(group))
            if size not in (0, len(group)):
                return False
        return True

    def dependency_cycles(self, ids: Sequence[str] | None = None) -> tuple[tuple[str, ...], ...]:
        """Declared dependency cycles, optionally restricted to a subset, deterministically."""
        return _find_dependency_cycles(self.dependencies, ids)

    def dependency_violations(self, order: Sequence[str]) -> tuple[tuple[str, str], ...]:
        """Declared ``(dependent, support)`` pairs whose required precedence is violated."""
        position = {pr_id: index for index, pr_id in enumerate(order)}
        return tuple(
            (dependent, support)
            for dependent, support in self.dependencies
            if dependent in position
            and support in position
            and position[support] > position[dependent]
        )

    def respects_dependencies(self, order: Sequence[str]) -> bool:
        """True when every declared dependency inside the order has support first."""
        return not self.dependency_violations(order)


def independent_set_upper_bound(ids: Sequence[str], relations: Relations) -> int:
    """A sound upper bound on selectable PRs under the declared relations.

    ``|R| <= n - nu`` where ``nu`` is the size of a maximum matching in the incompatibility
    graph; a greedy maximal matching is a lower bound on ``nu``, so ``n - |matching|`` is a
    valid upper bound (weaker than the optimum, never below it).

    Both terms are computed over the *selectable* set ``S``, not over every id. A PR that must be
    excluded is not in ``S``, and a PR whose dependency is not in ``S`` is not either: a
    dependency on an absent or unselectable PR cannot be satisfied, so the dependent drops out.
    Exclusions therefore cascade along dependency chains, and removing one PR can remove others.
    Computing ``S`` to a fixpoint keeps the bound sound under that cascade.

    Subtracting a matched pair is only valid for pairs *inside* ``S``. Pairing a selectable PR
    with an already-unselectable one would subtract that PR twice and certify a bound below the
    true optimum.
    """
    present = set(ids)
    if not relations.must_include <= present:
        # An include that is not in the universe makes every subset inadmissible.
        return 0
    selectable = {pr for pr in ids if pr not in relations.must_exclude}
    changed = True
    while changed:
        changed = False
        for dependent, support in relations.dependencies:
            if dependent in selectable and support not in selectable:
                selectable.discard(dependent)
                changed = True

    matched: set[str] = set()
    for left, right in relations.incompatible:
        if left in matched or right in matched:
            continue
        if left in selectable and right in selectable:
            matched.update((left, right))
    return max(len(selectable) - len(matched) // 2, 0)


def unresolved_must_include(relations: Relations, ids: Sequence[str]) -> list[str]:
    present = set(ids)
    return sorted(relations.must_include - present)


# --------------------------------------------------------------------------------------
# Certified bound with provenance
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class BoundAssessment:
    """One certified upper bound plus how it was produced.

    ``relaxed`` is always true for a bound produced by the solver: a maximum over a relaxation
    is an upper bound on the real optimum and never a feasible selection. The matching bound is
    relaxed for the same reason.
    """

    source: BoundSource
    value: int
    constraints: tuple[Any, ...] = ()
    solver_status: str = ""
    detail: str = ""
    proposal: tuple[str, ...] = ()
    degraded: bool = False

    @property
    def certified_constraint_count(self) -> int:
        return sum(1 for item in self.constraints if item.provenance.certifying)

    @property
    def heuristic_constraint_count(self) -> int:
        return sum(1 for item in self.constraints if not item.provenance.certifying)

    def constraints_by_provenance(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {
            "explicit": [],
            "proven": [],
            "heuristic": [],
        }
        for constraint in self.constraints:
            grouped.setdefault(str(constraint.provenance), []).append(constraint.to_dict())
        return grouped

    def to_dict(self, relations: Relations | None = None) -> dict[str, Any]:
        grouped = self.constraints_by_provenance()
        payload: dict[str, Any] = {
            "source": str(self.source),
            "value": self.value,
            "relaxed": True,
            "degraded": self.degraded,
            "solver_status": self.solver_status,
            "detail": self.detail,
            "constraints": [constraint.to_dict() for constraint in self.constraints],
            "constraints_by_provenance": grouped,
            "certified_constraint_count": self.certified_constraint_count,
            "heuristic_constraint_count": self.heuristic_constraint_count,
        }
        if relations is not None:
            payload["declared_relations"] = {
                "must_include": sorted(relations.must_include),
                "must_exclude": sorted(relations.must_exclude),
                "incompatible": [list(pair) for pair in relations.incompatible],
                "dependencies": [list(pair) for pair in relations.dependencies],
                "groups": [list(group) for group in relations.groups],
            }
        return payload


def compute_bound(
    ids: Sequence[str],
    relations: Relations,
    *,
    config: RunConfig | None = None,
    observations: Sequence[FailureObservation] = (),
    incumbent_size: int | None = None,
    canonical: Sequence[str] | None = None,
) -> BoundAssessment:
    """Certify an upper bound, preferring CP-SAT when it is enabled and usable.

    The matching bound is the fallback: an unsolved, unavailable or internally inconsistent
    solver bound is discarded and the degradation is reported in ``detail`` and ``degraded``.

    ``observations`` are complete evaluated assignments. Only conclusive failures whose scope
    covers the declared order space become ``proven`` no-goods; everything else is recorded as
    ``heuristic`` and kept out of the certified model.

    ``canonical`` is the order identities take in the run's snapshot, and it is what decides
    whether an evaluated assignment *is* the declared order space of its subset. Without it no
    observation can be proven, so evidence is recorded and left unused: guessing the order could
    certify a no-good for an assignment the search never evaluated.
    """
    fallback = independent_set_upper_bound(ids, relations)
    solver_config = config.optimization.solver if config is not None else SolverConfig()
    if config is None or not solver_config.enabled:
        return BoundAssessment(
            source=BoundSource.MATCHING,
            value=fallback,
            detail=(
                "matching bound: solver disabled by configuration"
                if config is not None
                else "matching bound: no run configuration supplied"
            ),
        )

    proven, heuristic = classify_failures(
        observations,
        canonical=tuple(canonical) if canonical is not None else (),
        ordering=str(config.optimization.ordering),
        limit=solver_config.max_no_goods,
        max_permutations_per_subset=config.optimization.max_permutations_per_subset,
        max_permutation_size=config.optimization.max_permutation_size,
        admissible=relations.admissible,
    )
    result = certified_upper_bound(
        ids,
        relations,
        proven_nogoods=proven,
        heuristic_nogoods=heuristic,
        seed=config.optimization.seed,
        max_deterministic_time=solver_config.max_deterministic_time,
    )
    if not result.solved:
        return BoundAssessment(
            source=BoundSource.MATCHING,
            value=fallback,
            constraints=result.constraints,
            solver_status=result.solver_status,
            detail=(
                f"matching bound: solver did not certify ({result.status}: {result.detail}); "
                f"matching bound {fallback} used instead"
            ),
            degraded=True,
        )

    bound = int(result.bound or 0)
    if incumbent_size is not None and bound < incumbent_size:
        return BoundAssessment(
            source=BoundSource.MATCHING,
            value=fallback,
            constraints=result.constraints,
            solver_status=result.solver_status,
            detail=(
                f"matching bound: solver bound {bound} is below the verified incumbent size "
                f"{incumbent_size}, which cannot both be true; the weaker bound is reported"
            ),
            degraded=True,
        )
    if bound > fallback:
        # A bound above the matching bound cannot be certified by a relaxation that contains
        # the same constraints; treat it as a solver fault rather than widening the gap.
        return BoundAssessment(
            source=BoundSource.MATCHING,
            value=fallback,
            constraints=result.constraints,
            solver_status=result.solver_status,
            detail=(
                f"matching bound: solver bound {bound} exceeds the matching bound {fallback}, "
                "which a relaxation over the same constraints cannot do"
            ),
            degraded=True,
        )
    return BoundAssessment(
        source=BoundSource.SOLVER,
        value=bound,
        constraints=result.constraints,
        solver_status=result.solver_status,
        detail=result.detail,
        proposal=result.selection,
    )


# --------------------------------------------------------------------------------------
# Search results
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class SolveVerifyLearnState:
    """Loop state: verified incumbent, certified no-goods, and search-only tabu exclusions."""

    incumbent: Evaluation | None = None
    certified_nogoods: tuple[tuple[str, ...], ...] = ()
    search_only_exclusions: list[tuple[str, ...]] = field(default_factory=list)
    iterations: int = 0

    def is_excluded(self, candidate: Iterable[str]) -> bool:
        key = frozenset(candidate)
        return any(frozenset(item) == key for item in self.search_only_exclusions)

    def exclude(self, candidate: Sequence[str]) -> None:
        if not self.is_excluded(candidate):
            self.search_only_exclusions.append(tuple(candidate))


@dataclass(slots=True)
class OrderSpaceScope:
    """Attempted-versus-theoretical coverage of the declared generated search domain.

    The generated search domain is the bounded set of distinct ordered candidates the declared
    ordering policy actually enumerates for each admissible subset. ``theoretical`` is the full
    declared order space for the largest explored subset (``n!`` under permutation ordering
    when the subset is admissible, one canonical order, or the guided policy's generated bound).
    ``attempted`` is the count actually generated or submitted for evaluation. ``truncated`` is
    true when an admissible subset's declared order space was not fully covered; an inadmissible
    subset has an empty declared space and is never marked truncated. A truncated scope permits
    only a claim over the generated domain and never a permutation-space exhaustion claim.
    """

    attempted: int = 0
    theoretical: int = 0
    truncated: bool = False

    def record(self, attempted: int, theoretical: int) -> None:
        if attempted < theoretical:
            self.truncated = True
        if (theoretical, attempted) > (self.theoretical, self.attempted):
            self.attempted = attempted
            self.theoretical = theoretical

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "theoretical": self.theoretical,
            "truncated": self.truncated,
        }

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()


def _declared_generated_domain(config: RunConfig) -> dict[str, Any]:
    """Declare the bounded order domain the ordering policy actually enumerates."""
    ordering = config.optimization.ordering
    if ordering is OrderingPolicy.CANONICAL:
        limit = 1
        semantics = "the canonical order of each admissible subset (1 declared order per subset)"
    elif ordering is OrderingPolicy.GUIDED:
        limit = config.optimization.guided_order.max_candidates
        semantics = (
            "the declared generated guided-order domain: at most "
            f"{limit} unique orders per admissible subset (canonical, admissible reverse, "
            "stable topological tie-breaks and seeded swap/insertion neighbourhood moves)"
        )
    else:
        limit = config.optimization.max_permutations_per_subset
        semantics = (
            "the declared generated permutation-order domain: at most "
            f"{limit} unique orders per admissible subset (canonical, reverse, then "
            "seeded unique samples)"
        )
    return {
        "ordering": str(ordering),
        "per_subset_order_limit": limit,
        "semantics": semantics,
    }


def _optimality_scope(config: RunConfig, order_space: OrderSpaceScope) -> str:
    """Describe the generated domain and coverage count backing an OPTIMAL claim."""
    domain = _declared_generated_domain(config)
    scope = (
        f"optimality claim scoped to {domain['semantics']}; "
        f"generated order-space evidence covers {order_space.attempted} of "
        f"{order_space.theoretical} theoretical orders for the explored subset"
    )
    if order_space.theoretical <= 0:
        return scope + "; no order-space coverage count is available"
    if order_space.truncated:
        return (
            scope
            + "; coverage is truncated, so this is not a permutation-space exhaustion claim"
        )
    return scope + "; the count accounts for the explored subset's declared order space"


@dataclass(slots=True)
class SearchResult:
    status: Status
    incumbent: Evaluation | None = None
    lower_bound: int = 0
    upper_bound: int = 0
    #: Logical evaluations reserved (including cache hits and checkpoint replays).
    evaluations: int = 0
    #: Evaluations that actually executed the evaluator.
    physical_evaluations: int = 0
    cache_hits: int = 0
    #: Evaluations answered from a checkpoint instead of being executed again.
    replayed: int = 0
    test_executions: int = 0
    #: True when the evaluation budget ran out; a wall-clock stop leaves it False.
    exhausted: bool = False
    #: True when the search stopped scheduling because its deadline fired.
    deadline_reached: bool = False
    #: Explicit stop reason: budget_exhausted, deadline, cancelled, interrupted or finished.
    stop_reason: str = ""
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    proofs: list[dict[str, Any]] = field(default_factory=list)
    bound: BoundAssessment | None = None
    #: Solve-verify-learn loop state; ``search_only_exclusions`` is never certified.
    solve_verify_learn: SolveVerifyLearnState = field(default_factory=SolveVerifyLearnState)
    #: Every distinct passing ordered candidate the search observed, in observation order.
    #: Final verification walks these ranked, so a contradicted incumbent has fallbacks.
    witnesses: list[Evaluation] = field(default_factory=list)
    #: Heuristic interaction-graph summary (RCO-19). Never proof evidence.
    interaction_graph: dict[str, Any] = field(default_factory=dict)
    adaptive: dict[str, Any] = field(default_factory=dict)
    mcts: dict[str, Any] = field(default_factory=dict)
    #: Attempted and theoretical order-space scope for the explored subset.
    order_space: OrderSpaceScope = field(default_factory=OrderSpaceScope)
    _claim_scope: str = ""

    @property
    def claim_scope(self) -> str:
        """Declared generated search domain scoping an OPTIMAL claim; empty otherwise."""
        if self.status is not Status.OPTIMAL:
            return ""
        return self._claim_scope

    @property
    def optimality_claim(self) -> dict[str, Any] | None:
        """Scoped optimality claim, or ``None`` when no OPTIMAL claim is made."""
        if self.status is not Status.OPTIMAL:
            return None
        return {
            "scope": self.claim_scope,
            "attempted_orders": self.attempted_orders,
            "theoretical_orders": self.theoretical_orders,
            "order_space_truncated": self.order_space_truncated,
        }

    def mark_optimal(self, reason: str, *, config: RunConfig) -> None:
        """Set OPTIMAL only with a claim explicitly scoped to the generated domain."""
        self.status = Status.OPTIMAL
        self.reason = reason
        self._claim_scope = _optimality_scope(config, self.order_space)

    @property
    def attempted_orders(self) -> int:
        return self.order_space.attempted

    @property
    def theoretical_orders(self) -> int:
        return self.order_space.theoretical

    @property
    def order_space_attempted(self) -> int:
        return self.order_space.attempted

    @property
    def order_space_theoretical(self) -> int:
        return self.order_space.theoretical

    @property
    def order_space_truncated(self) -> bool:
        return self.order_space.truncated

    @property
    def truncated(self) -> bool:
        return self.order_space.truncated

    def note_witness(self, evaluation: Evaluation) -> None:
        """Record a passing observation once, by ordered identity."""
        if not evaluation.passed:
            return
        order = tuple(evaluation.candidate.ordered_ids)
        if any(tuple(item.candidate.ordered_ids) == order for item in self.witnesses):
            return
        self.witnesses.append(evaluation)

    def ranked_witnesses(self, canonical: Sequence[str]) -> list[Evaluation]:
        """Deterministic ranked shortlist: cardinality descending, then canonical order.

        The adopted incumbent is always present, even when a caller constructed a result
        without going through ``adopt``.
        """
        rank = {pr_id: index for index, pr_id in enumerate(canonical)}
        pool = list(self.witnesses)
        if self.incumbent is not None:
            incumbent_order = tuple(self.incumbent.candidate.ordered_ids)
            if not any(tuple(item.candidate.ordered_ids) == incumbent_order for item in pool):
                pool.insert(0, self.incumbent)
        unique: dict[tuple[str, ...], Evaluation] = {}
        for item in pool:
            unique.setdefault(tuple(item.candidate.ordered_ids), item)

        def key(item: Evaluation) -> tuple:
            order = tuple(item.candidate.ordered_ids)
            return (
                -len(order),
                tuple(rank.get(pr_id, len(rank)) for pr_id in order),
                order,
            )

        return sorted(unique.values(), key=key)

    def adopt(self, evaluation: Evaluation) -> bool:
        """Record a verified incumbent if it is larger than the current one.

        The lower bound is updated in the same step. Keeping the two separate is what let a
        later, smaller passing probe replace a better greedy incumbent: the random stage used
        the stale lower bound, and the replacement then lowered the verified size.
        """
        size = len(evaluation.candidate.ordered_ids)
        current = (
            len(self.incumbent.candidate.ordered_ids) if self.incumbent is not None else 0
        )
        if not evaluation.passed or size <= max(current, self.lower_bound):
            return False
        self.incumbent = evaluation
        self.lower_bound = size
        self.note_witness(evaluation)
        return True

    @property
    def certified_gap(self) -> int:
        return max(self.upper_bound - self.lower_bound, 0)

    @property
    def relative_gap_percent(self) -> float | None:
        if self.upper_bound <= 0:
            return None
        return round(100.0 * (self.upper_bound - self.lower_bound) / self.upper_bound, 4)

    @property
    def selected(self) -> tuple[str, ...]:
        return self.incumbent.candidate.ordered_ids if self.incumbent else ()

    @property
    def proposal_tabu(self) -> tuple[tuple[str, ...], ...]:
        """Search-only proposal exclusions; never certified and never reported as proof."""
        return tuple(self.solve_verify_learn.search_only_exclusions)


# --------------------------------------------------------------------------------------
# Candidate generation helpers
# --------------------------------------------------------------------------------------


def iter_permutations_of(
    ids: Sequence[str], budget: int, seed: int, max_size: int | None = None
) -> Iterator[tuple[str, ...]]:
    """Lazily yield unique orderings to try for one subset, stopping at ``budget``.

    Order: canonical, then reversed canonical, then seeded random samples. The reversal is not
    cosmetic — under the ``incremental`` policy the prefix chain decides feasibility, and
    "producer before consumer" is frequently the reverse of canonical order (PR numbers do not
    encode dependencies).

    Sampling uses a local seeded generator and a ``seen`` set, so it never materialises the
    factorial order space. ``max_size`` is accepted for backwards compatibility only: a large
    subset is sampled lazily up to the configured budget instead of silently degrading to
    canonical-only. The yielded orders are the generated domain for this subset; when the budget
    is below the factorial count the domain is truncated and is never permutation-exhaustive.
    """
    del max_size
    base = tuple(ids)
    if budget <= 0:
        return
    yield base
    if budget <= 1 or len(base) <= 1:
        return

    reversed_order = tuple(reversed(base))
    seen = {base}
    produced = 1
    if reversed_order not in seen:
        seen.add(reversed_order)
        produced += 1
        yield reversed_order
    if produced >= budget:
        return

    total = math.factorial(len(base))
    rng = random.Random(f"{seed}:{'|'.join(base)}")
    while produced < budget and len(seen) < total:
        shuffled = list(base)
        rng.shuffle(shuffled)
        order = tuple(shuffled)
        if order in seen:
            continue
        seen.add(order)
        produced += 1
        yield order


def permutations_of(
    ids: Sequence[str], budget: int, seed: int, max_size: int | None = None
) -> list[tuple[str, ...]]:
    """Deterministic bounded list of orderings to try for one subset."""
    return list(iter_permutations_of(ids, budget, seed, max_size))


def _swap_and_insertion_neighbors(order: Sequence[str]) -> list[tuple[str, ...]]:
    """All distinct one-move orders reachable by swapping or reinserting one element."""
    base = tuple(order)
    if len(base) < 2:
        return []
    neighbors: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = {base}
    for source in range(len(base)):
        for target in range(len(base)):
            if source == target:
                continue
            moved = list(base)
            moved.insert(target, moved.pop(source))
            candidate = tuple(moved)
            if candidate not in seen:
                seen.add(candidate)
                neighbors.append(candidate)
    for left in range(len(base)):
        for right in range(left + 1, len(base)):
            swapped = list(base)
            swapped[left], swapped[right] = swapped[right], swapped[left]
            candidate = tuple(swapped)
            if candidate not in seen:
                seen.add(candidate)
                neighbors.append(candidate)
    return neighbors


def seeded_local_order_search(
    orders: Sequence[Sequence[str]] | Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations | None = None,
    max_candidates: int | None = None,
    budget: int | None = None,
    deadline: Callable[[], bool] | None = None,
) -> list[tuple[str, ...]]:
    """Deterministic, seed-driven local search over candidate orders.

    Starts from promising orders and expands locally with swap and insertion moves, keeping
    only orders that respect declared dependencies (and the declared relations). The move order
    is shuffled from ``optimization.seed`` but bounded by ``max_candidates`` (``guided_order``
    policy default, or an explicit ``budget``) and ``deadline``; the result is reproducible for
    a fixed seed and never exceeds the configured limit.
    """
    declared = relations or Relations()
    if orders and all(isinstance(item, str) for item in orders):
        seeds = [snapshot.canonical(tuple(orders))]  # type: ignore[arg-type]
    else:
        seeds = [
            tuple(order)
            for order in orders  # type: ignore[union-attr]
            if order and declared.respects_dependencies(order) and declared.admissible(order)
        ]
    limit = (
        max_candidates
        if max_candidates is not None
        else config.optimization.guided_order.max_candidates
    )
    if budget is not None:
        limit = min(limit, budget)
    if config.optimization.max_evaluations is not None:
        limit = min(limit, config.optimization.max_evaluations)
    if limit <= 0 or (deadline is not None and deadline()):
        return []

    produced: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    queue: list[tuple[str, ...]] = []

    def admit(order: Sequence[str]) -> bool:
        candidate = tuple(order)
        if len(produced) >= limit or candidate in seen:
            return False
        if not declared.respects_dependencies(candidate):
            return False
        if not declared.admissible(candidate):
            return False
        seen.add(candidate)
        produced.append(candidate)
        queue.append(candidate)
        return True

    for seed in seeds:
        admit(seed)
    base_key = "|".join(seeds[0]) if seeds else "|".join(snapshot.canonical_ids)
    rng = random.Random(f"{config.optimization.seed}:local-orders:{base_key}")
    cursor = 0
    while cursor < len(queue) and len(produced) < limit:
        if deadline is not None and deadline():
            break
        current = queue[cursor]
        cursor += 1
        neighbors = _swap_and_insertion_neighbors(current)
        rng.shuffle(neighbors)
        for neighbor in neighbors:
            if len(produced) >= limit:
                break
            if deadline is not None and deadline():
                break
            admit(neighbor)
    return produced[:limit]


#: Alias for callers that prefer the shorter name.
local_order_search = seeded_local_order_search


def _guided_order_candidates(
    canonical: Sequence[str],
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    *,
    graph: Any | None = None,
) -> list[tuple[str, ...]]:
    """Bounded unique orders forming the declared generated guided search domain.

    The domain is canonical, admissible reverse, then dependency-respecting topological orders
    whose tie-breaks may be ranked by ancestry/interaction evidence, then seeded local
    swap/insertion neighbourhood moves around those promising orders, capped at
    ``guided_order.max_candidates``. It is a bounded generated domain, not all permutations.
    """
    cycles = relations.dependency_cycles(canonical)
    if cycles:
        raise ConfigError(_cycle_diagnostics(cycles))
    limit = config.optimization.guided_order.max_candidates
    produced: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()

    def add(order: Sequence[str]) -> None:
        candidate = tuple(order)
        if len(produced) < limit and candidate not in seen:
            seen.add(candidate)
            produced.append(candidate)

    base = tuple(canonical)
    add(base)
    reverse = tuple(reversed(base))
    if reverse not in seen and relations.respects_dependencies(reverse):
        add(reverse)
    if len(produced) >= limit:
        return produced
    if graph is None and len(base) > 1:
        from rco.interaction import build_interaction_graph

        graph = build_interaction_graph(snapshot, include_git_hints=False)
    tie_breaks: list[Sequence[str]] = [base, reverse]
    if graph is not None:
        tie_breaks += [graph.stacked_order(base), graph.low_overlap_order(base)]
    for tie_break in tie_breaks:
        if len(produced) >= limit:
            break
        add(stable_topological_order(base, relations.dependencies, tie_break=tie_break))
    if len(produced) < limit:
        for order in seeded_local_order_search(
            produced,
            snapshot=snapshot,
            config=config,
            relations=relations,
            max_candidates=limit,
        ):
            add(order)
    return produced


def iter_order_candidates(
    ids: Sequence[str],
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    *,
    graph: Any | None = None,
) -> Iterator[tuple[str, ...]]:
    """Lazily yield admissible ordered candidates under the declared ordering policy."""
    canonical = snapshot.canonical(ids)
    if config.optimization.ordering is OrderingPolicy.CANONICAL:
        if relations.admissible(canonical):
            yield canonical
        return
    if config.optimization.ordering is OrderingPolicy.GUIDED:
        if not relations.admissible(canonical):
            return
        yield from _guided_order_candidates(
            canonical, snapshot, config, relations, graph=graph
        )
        return
    for order in iter_permutations_of(
        canonical,
        config.optimization.max_permutations_per_subset,
        config.optimization.seed,
        config.optimization.max_permutation_size,
    ):
        if relations.admissible(order):
            yield order


def order_candidates(
    ids: Sequence[str],
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    *,
    graph: Any | None = None,
) -> list[tuple[str, ...]]:
    """Bounded ordered candidates for a subset under the declared ordering policy."""
    return list(iter_order_candidates(ids, snapshot, config, relations, graph=graph))


def _theoretical_order_space(
    ids: Sequence[str],
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
) -> int:
    if not ids:
        return 0
    # Declared relations are set-level: either every order of an admissible subset is
    # admissible, or none is. An inadmissible subset therefore has an empty declared order
    # space (zero), not a space filtered down by the relations.
    if not relations.admissible(ids):
        return 0
    if config.optimization.ordering is OrderingPolicy.CANONICAL:
        return 1
    if config.optimization.ordering is OrderingPolicy.GUIDED:
        return len(
            _guided_order_candidates(
                snapshot.canonical(ids), snapshot, config, relations
            )
        )
    return math.factorial(len(ids))


def evaluate_subset(
    subset: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    evaluate: Evaluator,
    result: SearchResult,
    ledger: BudgetLedger | None = None,
) -> Evaluation | None:
    """Evaluate the generated orders declared for one subset, stopping at the first PASS.

    Under canonical ordering this is a single evaluation. Under permutation ordering it walks
    the generated order list (bounded by the policy), so an alternative order can rescue an
    otherwise failing subset, which is the point of that policy. Returns the last evaluation,
    or ``None`` when the subset has no admissible order or the budget ran out before one could
    be evaluated.

    Every candidate is reserved against the ledger *before* the evaluator is called, so a budget
    or deadline that runs out leaves the remaining orders unvisited rather than failed.
    """
    ledger = ledger or BudgetLedger(sink=result)
    last: Evaluation | None = None
    attempted = 0
    orders = iter_order_candidates(subset, snapshot, config, relations)
    while not ledger.exhausted():
        try:
            candidate = next(orders)
        except StopIteration:
            break
        last = ledger.submit(evaluate, candidate)
        if last is None:
            break
        attempted += 1
        if last.passed:
            break
    result.order_space.record(
        attempted, _theoretical_order_space(subset, snapshot, config, relations)
    )
    return last


# --------------------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------------------


def greedy_prefix_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    order: Sequence[str],
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    ledger: BudgetLedger | None = None,
) -> SearchResult:
    """FIFO-style greedy: extend the accepted set one PR at a time in ``order``.

    A PR is accepted when the extended candidate verifies. This is the throughput baseline, and
    it is also the first source of a verified incumbent in adaptive search.

    Each step reserves its evaluation from ``ledger`` before submitting, so a run that starts
    this step with two units of budget can spend at most two more; the order is walked only as
    far as the ledger allows and the unvisited PRs stay unvisited.
    """
    accepted: list[str] = []
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    ledger = ledger or BudgetLedger(sink=result)
    for pr_id in order:
        if ledger.exhausted():
            break
        if pr_id in relations.must_exclude or pr_id not in ids:
            continue
        trial = [*accepted, pr_id]
        candidates = order_candidates(trial, snapshot, config, relations)
        attempted = 0
        if not candidates:
            result.order_space.record(
                0, _theoretical_order_space(trial, snapshot, config, relations)
            )
            continue
        evaluation = ledger.submit(evaluate, candidates[0])
        if evaluation is not None:
            attempted += 1
        else:
            result.order_space.record(
                attempted, _theoretical_order_space(trial, snapshot, config, relations)
            )
            break
        for extra in candidates[1:]:
            if evaluation.passed or ledger.exhausted():
                break
            # A None here means the budget ran out before this order could be tried; the
            # previous evaluation stands and nothing is recorded as a failure.
            next_evaluation = ledger.submit(evaluate, extra)
            if next_evaluation is None:
                break
            attempted += 1
            evaluation = next_evaluation
        result.order_space.record(
            attempted, _theoretical_order_space(trial, snapshot, config, relations)
        )
        if evaluation.passed:
            accepted = list(evaluation.candidate.ordered_ids)
            result.adopt(evaluation)
    return result


def _baseline_orders(
    ids: Sequence[str],
    snapshot: Snapshot,
    *,
    graph: Any | None = None,
) -> dict[str, tuple[str, ...]]:
    """Deterministic alternative orderings used as baselines.

    ``low-overlap`` ranks by the interaction graph's actual overlap degree and weight, not by
    file count: a PR touching ten unique files has no overlap and ranks ahead of PRs sharing one
    file. Ties break canonically. The graph is heuristic and only orders proposals; it never
    prunes a candidate. ``stacked-order`` is added when the graph observes ancestry edges.
    """
    by_id = snapshot.by_id
    canonical = snapshot.canonical(ids)
    small_first = tuple(
        sorted(canonical, key=lambda pr: (by_id[pr].changed_lines, by_id[pr].id.zfill(12)))
    )
    if graph is None:
        from rco.interaction import build_interaction_graph

        graph = build_interaction_graph(snapshot, include_git_hints=False)
    low_overlap = graph.low_overlap_order(canonical)
    orders: dict[str, tuple[str, ...]] = {
        "fifo": tuple(canonical),
        "small-diff": small_first,
        "low-overlap": low_overlap,
    }
    if any(edge.kind == "stacked" for edge in graph.edges):
        orders["stacked-order"] = graph.stacked_order(canonical)
    return orders


# --------------------------------------------------------------------------------------
# Exhaustive reference (independent of the main search)
# --------------------------------------------------------------------------------------


def _align_batch_outcomes(
    requested: Sequence[tuple[str, ...]], outcomes: Sequence[Evaluation]
) -> list[Evaluation]:
    """Return batch results in submission order, rejecting substituted candidates.

    The batch contract is submission-ordered, but aligning by candidate identity makes the
    result independent of worker completion order even when a batch implementation collects
    futures as they finish. A candidate that was not requested, or one returned twice, is an
    internal error and raises rather than becoming evidence.
    """
    if len(outcomes) != len(requested):
        raise RuntimeError(
            f"batch evaluator returned {len(outcomes)} results for {len(requested)} candidates"
        )
    aligned = list(outcomes)
    if all(
        tuple(item.candidate.ordered_ids) == tuple(order)
        for item, order in zip(aligned, requested, strict=True)
    ):
        return aligned
    slots: list[Evaluation | None] = [None] * len(requested)
    by_order = {tuple(order): index for index, order in enumerate(requested)}
    returned: list[tuple[str, ...]] = []
    for item in outcomes:
        ids = tuple(item.candidate.ordered_ids)
        returned.append(ids)
        index = by_order.get(ids)
        if index is None or slots[index] is not None:
            raise RuntimeError(
                "evaluator returned a different candidate than requested: "
                f"requested {list(requested)}, got {returned}"
            )
        slots[index] = item
    if any(slot is None for slot in slots):  # pragma: no cover - length/unique guarantee
        raise RuntimeError(
            "evaluator returned a different candidate than requested: "
            f"requested {list(requested)}, got {returned}"
        )
    return [slot for slot in slots if slot is not None]


def evaluate_batches(
    orders: Sequence[tuple[str, ...]],
    *,
    evaluate: Evaluator,
    batch: BatchEvaluatorFn | None,
    ledger: BudgetLedger,
    batch_size: int = DEFAULT_BATCH_SIZE,
    result: SearchResult | None = None,
) -> list[tuple[tuple[str, ...], Evaluation]]:
    """Evaluate independent orders in bounded, deterministic batches.

    Duplicate order keys are single-flight: an order is reserved, submitted and recorded once,
    at its first position, however many proposals named it. Budget for a chunk is reserved from
    ``ledger`` before anything is submitted, so in-flight work can never oversubscribe the
    budget. Chunks are bounded by ``batch_size`` rather than submitting a whole combinatorial
    level, and every outcome is recorded and returned in submission order, so worker completion
    order never reaches a decision. Without a batch evaluator this is the reference serial
    path.
    """
    unique = list(dict.fromkeys(tuple(order) for order in orders))
    if not unique or ledger.deadline_reached():
        return []
    outcomes: list[tuple[tuple[str, ...], Evaluation]] = []
    if batch is None or batch_size <= 1 or len(unique) == 1:
        for order in unique:
            if ledger.exhausted():
                break
            outcome = ledger.submit(evaluate, order)
            if outcome is None:
                break
            outcomes.append((order, outcome))
            if result is not None and outcome.passed:
                result.note_witness(outcome)
        return outcomes
    index = 0
    while index < len(unique):
        if ledger.exhausted():
            break
        requested = unique[index:index + batch_size]
        granted = ledger.reserve_batch(len(requested))
        if granted <= 0:
            break
        submitted = requested[:granted]
        raw = list(batch(submitted))
        aligned = _align_batch_outcomes(submitted, raw)
        for order, outcome in zip(submitted, aligned, strict=True):
            ledger.record(outcome)
            outcomes.append((order, outcome))
            if result is not None and outcome.passed:
                # A level batch may observe several passing candidates before the caller stops
                # at the first one. Every observed PASS is a final-verification fallback.
                result.note_witness(outcome)
        if granted < len(requested):
            break
        index += granted
    return outcomes


def parallel_prefetch(
    candidates: Sequence[tuple[str, ...]],
    *,
    evaluate: Evaluator,
    batch: BatchEvaluatorFn | None,
    limit: int,
    ledger: BudgetLedger | None = None,
    result: SearchResult | None = None,
    batch_size: int | None = None,
) -> list[Evaluation]:
    """Evaluate up to ``limit`` candidates, in bounded parallel batches when available.

    Results are returned in submission order, so the caller's decisions never depend on which
    worker finished first. Duplicate order keys are evaluated once (single flight).

    ``ledger`` caps the work: a chunk larger than the remaining budget is truncated before
    anything is submitted, and with an unprefetched evaluator the deadline is checked before
    every call. A batch that was already submitted is allowed to finish (bounded in-flight
    completion); results returned are the ones that were granted.
    """
    selected = list(candidates[:limit])
    if not selected:
        return []
    if ledger is None:
        ledger = BudgetLedger(sink=result)
    outcomes = evaluate_batches(
        selected,
        evaluate=evaluate,
        batch=batch,
        ledger=ledger,
        batch_size=DEFAULT_BATCH_SIZE if batch_size is None else batch_size,
        result=result,
    )
    return [evaluation for _, evaluation in outcomes]


def checked_evaluator(evaluate: Evaluator) -> Evaluator:
    """Wrap an evaluator so a substituted verdict can never become evidence.

    There are two search funnels -- ``parallel_prefetch`` for the exact sweep and the closure in
    ``adaptive_search`` -- so the contract is enforced by wrapping at both entry points rather than
    at any one call site inside them.

    A substituted candidate (a failing prefix, a stale cache entry, a buggy oracle) would otherwise
    be recorded as evidence about an order nobody evaluated, and a no-good would certify a
    constraint that was never tested. A mismatch is an internal error and raises: degrading it to
    UNKNOWN would hide the bug behind a plausible-looking result.
    """

    def checked(order: tuple[str, ...]) -> Evaluation:
        evaluation = evaluate(order)
        returned = tuple(evaluation.candidate.ordered_ids)
        if returned != tuple(order):
            raise RuntimeError(
                "evaluator returned a different candidate than requested: "
                f"requested {tuple(order)}, got {returned}"
            )
        return evaluation

    return checked


def exhaustive_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    batch: BatchEvaluatorFn | None = None,
    deadline: Callable[[], bool] | None = None,
) -> SearchResult:
    """Reference optimiser over the declared generated search domain.

    Deliberately simple and unused by the production path. It enumerates every admissible
    subset, cardinality descending, and for each subset only the ordered candidates generated by
    ``order_candidates`` under the declared ordering policy and bounds. Feasibility is not
    monotone, so a failing subset never excludes its supersets: every size is enumerated.

    A size is *closed* only when every candidate generated for that level in the declared
    generated search domain failed conclusively. An inconclusive outcome (timeout,
    infrastructure failure, flaky, unresolved) leaves that size open, so a pass found below it
    is a feasible incumbent whose upper bound is the largest open size -- never OPTIMAL. An
    inconclusive candidate on the same level as the pass does not open anything: that size is
    already achieved by the pass, and everything above it was closed separately. INFEASIBLE is
    claimed only when the declared generated search domain produced conclusive failures.

    The evaluation budget (``optimization.max_evaluations``) and the optional ``deadline`` are
    honoured here as in the adaptive search. Stopping early leaves the unvisited levels open:
    the result is a partial bound (never OPTIMAL from incomplete coverage), ``exhausted`` says
    whether the budget ran out, and ``deadline_reached`` says whether the clock stopped it. An
    unvisited candidate is never recorded as a failure.

    Under ``permutation`` ordering each subset contributes at most
    ``max_permutations_per_subset`` generated orders (and ``max_permutation_size`` is a legacy
    compatibility field). The resulting optimality claim is scoped to that generated order
    domain, not to the full factorial permutation space unless the coverage count proves the
    generated domain covers the whole space.
    """
    evaluate = checked_evaluator(evaluate)
    canonical = snapshot.canonical(ids)
    n = len(canonical)
    if n > config.optimization.exhaustive_limit:
        raise ValueError(
            f"exhaustive reference refuses {n} PRs (limit {config.optimization.exhaustive_limit})"
        )
    result = SearchResult(
        status=Status.UNKNOWN,
        upper_bound=n,
        bound=BoundAssessment(
            source=BoundSource.EXHAUSTIVE,
            value=n,
            detail=(
                "exhaustive sweep: the reference enumerates every admissible subset within "
                "its declared generated search domain, so its own sweep certifies the bound"
            ),
        ),
    )
    ledger = BudgetLedger(
        limit=config.optimization.max_evaluations or 0,
        deadline=deadline,
        sink=result,
    )
    #: Largest cardinality whose level contained an inconclusive candidate. While it stays above
    #: the incumbent, a larger pass is still possible and no optimality claim is sound.
    open_size = 0
    #: Largest cardinality left partly or wholly unvisited because the budget or deadline ran
    #: out. Same effect on the bound as an inconclusive level, and never a proved failure.
    interrupted_size = 0
    for size in range(n, 0, -1):
        if ledger.exhausted():
            interrupted_size = max(interrupted_size, size)
            result.deadline_reached = ledger.deadline_reached()
            break
        level: list[tuple[str, ...]] = []
        for subset in itertools.combinations(canonical, size):
            if not relations.admissible(subset):
                continue
            # Under permutation ordering every explored order of the subset is a distinct
            # candidate; under canonical ordering there is exactly one.
            candidates = order_candidates(subset, snapshot, config, relations)
            level.extend(candidates)
            result.order_space.record(
                len(candidates),
                _theoretical_order_space(subset, snapshot, config, relations),
            )
        if not level:
            continue
        # Level-synchronous: the level is evaluated in bounded ordered batches, truncated to
        # what the ledger can still grant. A batch already submitted runs to completion.
        probes = parallel_prefetch(
            level,
            evaluate=evaluate,
            batch=batch,
            limit=len(level),
            ledger=ledger,
            result=result,
            batch_size=config.optimization.workers,
        )
        if len(probes) < len(level):
            # The level was truncated by the budget or the deadline; the unvisited candidates
            # of this size were never evaluated and must not be treated as failures.
            interrupted_size = max(interrupted_size, size)
            result.deadline_reached = ledger.deadline_reached()
        for probe in probes:
            if probe.passed:
                result.note_witness(probe)
                result.adopt(probe)
                upper = max(open_size, interrupted_size)
                if upper > size:
                    # A larger cardinality was left unresolved or unvisited, so a better
                    # selection may exist.
                    result.upper_bound = upper
                    result.status = Status.FEASIBLE
                    result.reason = (
                        f"passing candidate of size {size} in the declared generated search "
                        f"domain; cardinality {upper} was left unresolved, so optimality "
                        "within that domain is not proven"
                    )
                    result.bound = BoundAssessment(
                        source=BoundSource.EXHAUSTIVE,
                        value=upper,
                        detail=(
                            f"cardinality {upper} was not closed (inconclusive or unvisited) "
                            "in the declared generated search domain and stays open; smaller "
                            "cardinalities were excluded"
                        ),
                    )
                else:
                    result.upper_bound = size
                    result.mark_optimal(
                        f"exhaustive sweep found a passing candidate of size {size} in the "
                        "declared generated search domain; every larger generated candidate "
                        "was excluded",
                        config=config,
                    )
                    result.bound = BoundAssessment(
                        source=BoundSource.EXHAUSTIVE,
                        value=size,
                        detail=(
                            "all larger candidates in the declared generated search domain "
                            "were excluded before this pass "
                            f"({result.order_space.attempted} of "
                            f"{result.order_space.theoretical} orders covered for the "
                            "explored subset)"
                        ),
                    )
                return result
            if not probe.conclusive_failure:
                open_size = max(open_size, size)
                result.notes.append(
                    f"candidate {probe.candidate.ordered_ids} returned {probe.outcome}; "
                    "this is not evidence of infeasibility"
                )
        if len(probes) < len(level):
            break
    budget_hit = bool(ledger.limit and ledger.logical >= ledger.limit)
    result.exhausted = budget_hit
    result.deadline_reached = ledger.deadline_reached()
    if open_size or interrupted_size:
        # The largest cardinality left open or unvisited bounds the optimum from above. With no
        # verified incumbent the sweep reports the full universe as its bound, as it did before
        # budgets were honoured, rather than claiming anything about unvisited levels.
        result.lower_bound = 0
        result.status = Status.UNKNOWN
        result.upper_bound = n
        if interrupted_size:
            result.reason = (
                "the sweep stopped before every cardinality was evaluated; the largest "
                f"unvisited level ({interrupted_size}) stays open, so no pass and no "
                "infeasibility is proven"
            )
        else:
            result.reason = (
                "no admissible subset verified, but at least one candidate failed "
                "inconclusively, so infeasibility is not proven"
            )
        return result
    result.status = Status.INFEASIBLE
    result.upper_bound = 0
    result.reason = (
        "every non-empty admissible subset in the declared generated search domain failed "
        "conclusively"
    )
    return result


# --------------------------------------------------------------------------------------
# Adaptive search (milestone 1: full-set probe, greedy incumbents, no-good evidence)
# --------------------------------------------------------------------------------------


def delta_debug(
    failing: Sequence[str],
    *,
    evaluate: Evaluator,
    snapshot: Snapshot,
    config: RunConfig,
    result: SearchResult,
    max_probes: int = 24,
    ledger: BudgetLedger | None = None,
) -> tuple[str, ...]:
    """Minimise an observed failing set, keeping a conclusive failure at every step.

    The output is not a proven universally-incompatible group; it is evidence that "this exact
    set fails in the declared generated orders". It is recorded as a no-good over exactly that
    set.

    Every probe is reserved from ``ledger`` first. A probe the budget cannot pay for is not
    submitted and not interpreted: the minimisation simply stops at the last conclusive failure.
    """
    current = list(snapshot.canonical(failing))
    probes = 0
    ledger = ledger or BudgetLedger(sink=result)
    chunk = max(len(current) // 2, 1)
    while len(current) > 1 and probes < max_probes and not ledger.exhausted():
        found = False
        for start in range(0, len(current), chunk):
            without = [
                pr for index, pr in enumerate(current) if not (start <= index < start + chunk)
            ]
            if not without:
                continue
            probe = ledger.submit(evaluate, snapshot.canonical(without))
            if probe is None:
                # No budget left: stop without touching ``found``.
                return tuple(current)
            probes += 1
            if probe.conclusive_failure:
                current = without
                found = True
                break
        if not found:
            if chunk == 1:
                break
            chunk = max(chunk // 2, 1)
    return tuple(current)


def _run_solve_verify_learn_loop(
    canonical: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    evaluate: Evaluator,
    observations: Sequence[FailureObservation],
    evaluated_sets: set[frozenset[str]],
    result: SearchResult,
    ledger: BudgetLedger,
    spent: Callable[[], bool],
    checkpoint: Callable[[str], None],
    budget: int,
) -> None:
    """Bounded CP-SAT solve-verify-learn loop over the existing evaluation budget.

    Every iteration reproposes a maximal admissible set above the incumbent under the
    search-only tabu set; only ``classify_failures`` may tighten the certified relaxation.
    """
    state = result.solve_verify_learn
    solver_config = config.optimization.solver
    if not solver_config.enabled:
        return

    def classify() -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]]:
        return classify_failures(
            observations,
            canonical=tuple(canonical),
            ordering=str(config.optimization.ordering),
            limit=solver_config.max_no_goods,
            max_permutations_per_subset=config.optimization.max_permutations_per_subset,
            max_permutation_size=config.optimization.max_permutation_size,
            admissible=relations.admissible,
        )

    max_iterations = budget if budget > 0 else 256
    while not spent() and state.iterations < max_iterations:
        state.iterations += 1
        checkpoint("solver_proposal")
        proven, heuristic = classify()
        state.certified_nogoods = proven
        proposal = propose_selection(
            canonical,
            relations,
            proven_nogoods=proven,
            heuristic_nogoods=heuristic,
            search_only_nogoods=tuple(state.search_only_exclusions),
            seed=config.optimization.seed,
            max_deterministic_time=solver_config.max_deterministic_time,
        )
        if not proposal.solved or not proposal.selection:
            break
        selection = tuple(proposal.selection)
        candidate = snapshot.canonical(selection)
        incumbent_ids = result.selected
        if (
            len(candidate) != len(selection)
            or not relations.admissible(candidate)
            or len(candidate) <= max(result.lower_bound, len(incumbent_ids))
            or candidate == incumbent_ids
        ):
            break
        if state.is_excluded(candidate) or frozenset(candidate) in evaluated_sets:
            witness = next(
                (
                    item
                    for item in result.witnesses
                    if item.passed
                    and frozenset(item.candidate.ordered_ids) == frozenset(candidate)
                ),
                None,
            )
            if witness is not None and result.adopt(witness):
                result.notes.append(
                    "incumbent improved by the CP-SAT maximal-selection proposal"
                )
                state.incumbent = result.incumbent
                continue
            state.exclude(candidate)
            result.notes.append(
                "the CP-SAT proposal repeated an evaluated set; recorded as search-only"
            )
            continue
        orders = order_candidates(candidate, snapshot, config, relations)
        if not orders:
            state.exclude(candidate)
            continue
        remaining = ledger.remaining()
        if (remaining is not None and len(orders) > remaining) or ledger.exhausted():
            result.notes.append(
                "the CP-SAT maximal-selection proposal was not evaluated: "
                f"{len(orders)} evaluation(s) needed, not affordable within the budget"
            )
            break
        probe = evaluate_subset(
            candidate,
            snapshot=snapshot,
            config=config,
            relations=relations,
            evaluate=evaluate,
            result=result,
            ledger=ledger,
        )
        if probe is not None and probe.passed:
            if result.adopt(probe):
                result.notes.append(
                    "incumbent improved by the CP-SAT maximal-selection proposal"
                )
            state.incumbent = result.incumbent
            continue
        if probe is None:
            break
        proven_after, _ = classify()
        state.certified_nogoods = proven_after
        if not any(frozenset(item) == frozenset(candidate) for item in proven_after):
            state.exclude(candidate)
        result.notes.append(
            "the CP-SAT maximal-selection proposal did not verify; a relaxation maximum is "
            "not a candidate"
        )
    state.certified_nogoods, _ = classify()
    state.incumbent = result.incumbent


def _probe_solver_proposal(
    assessment: BoundAssessment,
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    canonical: Sequence[str],
    evaluate: Evaluator,
    evaluated_sets: set[frozenset[str]],
    result: SearchResult,
    budget: int,
    spent: Callable[[], bool],
    ledger: BudgetLedger | None = None,
) -> None:
    """Evaluate the solver's maximal selection as one candidate proposal.

    The proposal is a hypothesis about where a large verified set might be. It is evaluated
    only when it is larger than the incumbent, has not been evaluated, is admissible under the
    declared relations, and the budget can pay for every one of its declared orders. A proposal
    that does not fit is skipped whole: truncating an order list would record a failure the
    search never honestly observed.
    """
    if assessment.source is not BoundSource.SOLVER or not assessment.proposal:
        return
    proposal = tuple(assessment.proposal)
    try:
        candidate = snapshot.canonical(pr for pr in proposal if pr in canonical)
    except KeyError:  # pragma: no cover - the pool comes from the same snapshot
        return
    incumbent_ids = (
        tuple(result.incumbent.candidate.ordered_ids) if result.incumbent is not None else ()
    )
    viable = (
        len(candidate) == len(proposal)
        and relations.admissible(candidate)
        and len(candidate) > result.lower_bound
        and tuple(candidate) != incumbent_ids
        and frozenset(candidate) not in evaluated_sets
    )
    if not viable:
        return
    orders = order_candidates(candidate, snapshot, config, relations)
    if not orders:
        return
    if ledger is None:
        ledger = BudgetLedger(limit=budget, deadline=spent, sink=result)
        # Bare callers (tests, external callers) report the spend so far through the result.
        ledger.logical = result.evaluations
    remaining = ledger.remaining()
    affordable = remaining is None or len(orders) <= remaining
    if not affordable or ledger.exhausted():
        result.notes.append(
            "the CP-SAT maximal-selection proposal was not evaluated: "
            f"{len(orders)} evaluation(s) needed, not affordable within the budget"
        )
        return
    probe = evaluate_subset(
        candidate,
        snapshot=snapshot,
        config=config,
        relations=relations,
        evaluate=evaluate,
        result=result,
        ledger=ledger,
    )
    if probe is not None and probe.passed:
        if result.adopt(probe):
            result.notes.append("incumbent improved by the CP-SAT maximal-selection proposal")
        return
    result.notes.append(
        "the CP-SAT maximal-selection proposal did not verify; a relaxation maximum is not a "
        "candidate"
    )


def adaptive_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    deadline: Callable[[], bool] | None = None,
    batch: BatchEvaluatorFn | None = None,
    progress: SearchProgress | None = None,
) -> SearchResult:
    """Budgeted search: verified incumbent first, then bounded improvement attempts.

    Milestone 1 scope: whole-set probe, greedy incumbents over alternative orders, seeded
    random subsets and delta-debugging evidence. No constraint solver and no proof of
    optimality beyond what conclusive evidence supports inside the declared generated search
    domain. Any OPTIMAL result carries a ``claim_scope`` limited to that domain and its
    order-space coverage count; an unproven or budget-truncated run makes no exhaustion claim.

    The certified bound is computed from declared relations and conclusive evidence only. A
    CP-SAT model is used when ``optimization.solver.enabled`` is set; otherwise the matching
    bound is reported. Solver proposals drive a bounded solve-verify-learn loop: each proposal
    is a maximal admissible set strictly above the incumbent, and only conclusive evidence
    covering the declared proof space may tighten the certified relaxation.

    ``progress`` carries a checkpoint in and back out. Recorded observations are replayed from
    the checkpoint instead of being evaluated again, so a resumed run continues where it
    stopped: it does not re-walk the proposal sequence, and it cannot spend budget twice on the
    same candidate.
    """
    evaluate = checked_evaluator(evaluate)
    canonical = list(snapshot.canonical(ids))
    n = len(canonical)
    budget = config.optimization.max_evaluations or 0
    observations: list[FailureObservation] = []
    bound = compute_bound(canonical, relations, config=config, canonical=canonical)
    result = SearchResult(status=Status.UNKNOWN, upper_bound=bound.value, bound=bound)
    from rco.interaction import build_interaction_graph

    graph = build_interaction_graph(snapshot, include_git_hints=True)
    result.interaction_graph = graph.summary()
    from rco.search import mcts
    from rco.search.adaptive import Ranking, explore

    history = mcts.History() if config.optimization.mcts.rounds else None
    ranking = (
        Ranking(snapshot, config, graph)
        if config.optimization.adaptive.rounds or history is not None else None
    )
    missing = unresolved_must_include(relations, canonical)
    if missing:
        result.status = Status.INFEASIBLE
        result.upper_bound = 0
        result.stop_reason = "finished"
        result.reason = f"must-include PRs are not eligible: {missing}"
        return result

    # Replay: everything the previous run observed is answered from the checkpoint. This runs
    # through the same evaluate() wrapper as a fresh evaluation, so the search's own state --
    # observations, evaluated sets, counters -- is reconstructed rather than special-cased.
    previous = list(progress.observations) if progress is not None else []
    if progress is not None:
        progress.journal = [e for e in progress.journal if e.get("status") == "committed"]
        if progress.journal:
            previous = [
                (tuple(e["order"]), str(e.get("outcome", "")), bool(e.get("from_cache")))
                for e in progress.journal
            ]
        elif previous:
            progress.journal = [
                {"seq": i, "order": list(o), "status": "committed", "outcome": v,
                 "from_cache": c, "phase": progress.phase, "budget_reservation": i + 1}
                for i, (o, v, c) in enumerate(previous)
            ]
        progress.replay_cursor = 0
        progress.stop_reason = ""

    # One ledger for the whole search: every path below (subset, greedy, delta-debug, solver
    # proposal, random, repair) reserves through it before submitting, so the budget bounds all
    # of them and the counts cannot drift apart.
    ledger = BudgetLedger(limit=budget, deadline=deadline, sink=result)

    def spent() -> bool:
        return ledger.exhausted()

    # Every evaluation is retained as an observation. Classification happens once, when the
    # bound is recomputed: a no-good is certifying only if its scope covers the declared order
    # space, which depends on the ordering policy, not on the call site.
    inner_evaluate = evaluate
    evaluated_sets: set[frozenset[str]] = set()
    replay_index = 0

    def sync_observations() -> None:
        if progress is None:
            return
        progress.observations = [
            (tuple(e["order"]), str(e.get("outcome", "")), bool(e.get("from_cache")))
            for e in progress.journal if e.get("status") == "committed"
        ]
        progress.evaluations_spent = len(progress.observations)

    def persist() -> None:
        if progress is not None and progress.persist is not None:
            progress.persist()

    def replay(order: tuple[str, ...]) -> Evaluation | None:
        """Answer from the checkpoint when this candidate was already evaluated, else None."""
        nonlocal replay_index
        if replay_index >= len(previous):
            return None
        recorded_order, recorded_outcome, recorded_cache = previous[replay_index]
        if tuple(recorded_order) != tuple(order):
            raise CheckpointError(
                "checkpoint replay mismatch: recorded order "
                f"{list(recorded_order)} does not match requested order {list(order)}; "
                "refusing to continue as fresh work. Start a new isolated run "
                "(resume=False or --new-run) after verifying the snapshot and configuration."
            )
        replay_index += 1
        if progress is not None:
            progress.replay_cursor = replay_index
            progress.mark_frontier(pending=False)
            persist()
        evidence = progress.journal[replay_index - 1].get("evidence_ref", {}) if progress else {}
        return Evaluation(
            candidate=Candidate(tuple(order)),
            result_sha=evidence.get("result_sha"),
            tree_sha=evidence.get("tree_sha"),
            outcome=Outcome(recorded_outcome),
            duration_ms=0,
            from_cache=recorded_cache,
        )

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        # The ledger owns all counting. It reserved this evaluation before calling us; here we
        # only answer from the checkpoint when possible and mark the answer so the ledger can
        # classify it as a replay rather than a physical execution or a cache hit.
        recorded = replay(order)
        entry: dict[str, Any] | None = None
        step = None
        if recorded is not None:
            evaluation = recorded
            if history is not None and progress is not None:
                step = progress.journal[replay_index - 1].get("mcts_step")
            ledger.mark_replayed()
        else:
            if progress is not None:
                entry = {
                    "seq": len(progress.journal), "order": list(order), "status": "pending",
                    "outcome": None, "from_cache": False, "phase": progress.phase,
                    "budget_reservation": ledger.logical,
                    "evidence_ref": {"candidate": Candidate(tuple(order)).key()},
                }
                progress.journal.append(entry)
                progress.mark_frontier(pending=True, next_order=list(order))
                persist()
            evaluation = inner_evaluate(order)
            if history is not None:
                step = mcts.blocking_step(evaluation)
            if entry is not None:
                if step is not None:
                    entry["mcts_step"] = step
                entry.update({
                    "status": "committed", "outcome": str(evaluation.outcome),
                    "from_cache": bool(evaluation.from_cache),
                    "evidence_ref": {"candidate": Candidate(tuple(order)).key(),
                                     "tree_sha": evaluation.tree_sha,
                                     "result_sha": evaluation.result_sha},
                })
                progress.mark_frontier(pending=False)
                sync_observations()
                persist()
        # Identity is enforced at the ``parallel_prefetch`` boundary, which every search path
        # funnels through, so the order recorded here is the order that was asked about.
        if evaluation.passed:
            # Every passing observation is a candidate for final verification, not only the
            # incumbent: if the incumbent is contradicted a smaller verified witness may hold.
            result.note_witness(evaluation)
        if ranking is not None:
            if history is not None and order not in ranking.seen:
                history.observe(evaluation, step)
            ranking.observe(evaluation)
        evaluated_sets.add(frozenset(order))
        observations.append(
            FailureObservation(
                ordered_ids=tuple(order),
                conclusive=evaluation.conclusive_failure,
            )
        )
        return evaluation

    def checkpoint(phase: str) -> None:
        """Record progress so a later resume continues from where this run stopped.

        Called at every step boundary and at each budget-consuming loop head, so the record is
        never more than one step behind. The observation list includes replayed entries, so one
        checkpoint always describes the whole search and a resume never has to chain earlier ones.

        This is the durable counterpart to the evidence cache, which only stores conclusive
        outcomes (see ``CandidateEvaluator``): a run that exhausts its budget mid-greedy has
        spent evaluations the cache discards, and without this record those would be paid for
        again on every resume. Entries are also persisted as they commit.
        """
        if progress is None:
            return
        progress.phase = phase
        sync_observations()
        progress.evaluations_spent = max(progress.evaluations_spent, result.evaluations)
        progress.lower_bound = result.lower_bound
        progress.upper_bound = result.upper_bound
        progress.mark_frontier(pending=False)
        persist()

    # 1. Whole eligible set first: a pass here is optimal within the declared generated domain.
    checkpoint("whole_set_probe")
    whole = [pr for pr in canonical if pr not in relations.must_exclude]
    if whole and relations.admissible(whole) and not spent():
        probe = evaluate_subset(
            whole,
            snapshot=snapshot,
            config=config,
            relations=relations,
            evaluate=evaluate,
            result=result,
            ledger=ledger,
        )
        if probe is not None and probe.passed:
            result.adopt(probe)
            result.upper_bound = result.lower_bound
            result.mark_optimal(
                "the entire eligible set verified; optimality is scoped to the declared "
                "generated search domain",
                config=config,
            )
            result.stop_reason = "finished"
            return result
        if ranking is None and probe is not None and probe.conclusive_failure and len(whole) > 1:
            result.notes.append(
                "whole-set probe failed conclusively in every order generated for the declared "
                "search domain; feasibility is not monotone, so no subset is excluded by this "
                "observation"
            )
            minimised = delta_debug(
                whole,
                evaluate=evaluate,
                snapshot=snapshot,
                config=config,
                result=result,
                ledger=ledger,
            )
            result.proofs.append(
                {
                    "kind": "observed_failure",
                    "prs": list(minimised),
                    "scope": "this exact set in the declared generated order domain",
                    "excludes": "exactly this assignment",
                }
            )

    # Opt-in: use the early delta-debugging slot for bounded destroy/repair proposals.
    # The common evaluator rebuilds the posterior from each journaled outcome on resume.
    if ranking is not None:
        if history is not None:
            mcts.explore(
                snapshot=snapshot, config=config, relations=relations, ids=canonical, graph=graph,
                evaluate=evaluate, ledger=ledger, result=result, ranking=ranking,
                history=history, checkpoint=checkpoint,
            )
        if config.optimization.adaptive.rounds:
            explore(
                snapshot=snapshot, config=config, relations=relations, ids=canonical, graph=graph,
                evaluate=evaluate, ledger=ledger, result=result, ranking=ranking,
                checkpoint=checkpoint,
            )
        if result.incumbent and result.lower_bound == result.upper_bound:
            result.mark_optimal("verified incumbent meets the certified bound", config=config)
            result.stop_reason = "finished"
            return result

    # 2. Greedy incumbents over deterministic alternative orderings. The interaction graph is
    # heuristic: it ranks orders and publishes diagnostics, and never prunes or proves anything.
    for name, order in _baseline_orders(whole or canonical, snapshot, graph=graph).items():
        checkpoint(f"greedy:{name}")
        if spent():
            break
        greedy = greedy_prefix_search(
            whole or canonical,
            snapshot=snapshot,
            order=order,
            config=config,
            evaluate=evaluate,
            relations=relations,
            ledger=ledger,
        )
        if greedy.incumbent and result.adopt(greedy.incumbent):
            result.notes.append(f"incumbent improved by {name} greedy")

    # 3. Bounded solve-verify-learn loop: keep proposing the CP-SAT model's maximal admissible
    # selection strictly above the incumbent. Proven no-goods tighten the certified relaxation;
    # search-only exclusions steer the next proposal without ever being reported as certified.
    checkpoint("solver_proposal")
    observations_at_proposal = len(observations)
    refreshed = compute_bound(
        canonical,
        relations,
        config=config,
        observations=observations,
        incumbent_size=result.lower_bound or None,
        canonical=canonical,
    )
    if refreshed.value <= result.upper_bound:
        result.bound = refreshed
        result.upper_bound = refreshed.value
    _run_solve_verify_learn_loop(
        canonical,
        snapshot=snapshot,
        config=config,
        relations=relations,
        evaluate=evaluate,
        observations=observations,
        evaluated_sets=evaluated_sets,
        result=result,
        ledger=ledger,
        spent=spent,
        checkpoint=checkpoint,
        budget=budget,
    )

    # 4. Seeded random subsets, largest first, to escape greedy local optima. Subsets are
    # generated deterministically, then each is evaluated in its declared orders.
    rng = random.Random(config.optimization.seed)
    pool = whole or canonical
    subsets: list[tuple[str, ...]] = []
    attempts = 0
    while attempts < 64 and n > 2:
        attempts += 1
        low = min(result.lower_bound + 1, n)
        size = rng.randint(max(2, low), n)
        subset = snapshot.canonical(rng.sample(pool, k=min(size, len(pool))))
        if subset and subset not in subsets:
            subsets.append(subset)
    for subset in subsets:
        checkpoint("random_subsets")
        if spent():
            break
        probe = evaluate_subset(
            subset,
            snapshot=snapshot,
            config=config,
            relations=relations,
            evaluate=evaluate,
            result=result,
            ledger=ledger,
        )
        if probe is not None and probe.passed and result.adopt(probe):
            result.notes.append("incumbent improved by seeded random subset")

    # 5. Repair-by-inclusion around the incumbent: try adding each excluded PR, one inclusion
    # level at a time so an accepted addition is visible to the next level.
    while result.incumbent is not None and not spent():
        checkpoint("repair_by_inclusion")
        chosen = list(result.incumbent.candidate.ordered_ids)
        excluded = [
            pr for pr in canonical if pr not in chosen and pr not in relations.must_exclude
        ]
        if not excluded:
            break
        improved = False
        for pr in excluded:
            checkpoint(f"repair_by_inclusion:{pr}")
            if spent():
                break
            probe = evaluate_subset(
                [*chosen, pr],
                snapshot=snapshot,
                config=config,
                relations=relations,
                evaluate=evaluate,
                result=result,
                ledger=ledger,
            )
            if probe is not None and probe.passed and result.adopt(probe):
                chosen = list(probe.candidate.ordered_ids)
                improved = True
                result.notes.append(f"incumbent improved by inclusion of {pr}")
        if not improved:
            break

    # 6. Status and bounds. Step 3 already re-solved the model; it is solved again only when
    # proposal evaluation added evidence. A proven no-good can only tighten a relaxation, so
    # the value never rises: a degraded or higher re-assessment is discarded and the reported
    # bound stays where it was.
    if result.incumbent is not None:
        result.lower_bound = len(result.incumbent.candidate.ordered_ids)
    revisited = refreshed
    if len(observations) != observations_at_proposal:
        revisited = compute_bound(
            canonical,
            relations,
            config=config,
            observations=observations,
            incumbent_size=result.lower_bound if result.incumbent is not None else None,
            canonical=canonical,
        )
    if revisited.value <= result.upper_bound:
        if revisited.value < result.upper_bound:
            result.upper_bound = revisited.value
            if revisited.source is BoundSource.SOLVER and revisited.constraints:
                grouped = revisited.constraints_by_provenance()
                result.notes.append(
                    f"certified bound tightened to {revisited.value} by "
                    f"{len(grouped['proven'])} proven and {len(grouped['explicit'])} explicit "
                    "constraints"
                )
        result.bound = revisited
    if result.lower_bound == result.upper_bound and result.incumbent is not None:
        result.mark_optimal(
            "verified incumbent meets the certified bound; optimality is scoped to the "
            "declared generated search domain",
            config=config,
        )
    elif result.incumbent is not None:
        exhausted = budget > 0 and result.evaluations >= budget
        result.status = Status.BUDGET_EXHAUSTED if exhausted else Status.FEASIBLE
        result.exhausted = exhausted
        result.deadline_reached = ledger.deadline_reached()
        if not result.reason:
            result.reason = (
                "verified incumbent found; certified upper bound not reached"
                if not exhausted
                else "evaluation budget exhausted with a verified incumbent"
            )
    elif result.upper_bound == 0:
        result.status = Status.INFEASIBLE
        result.reason = result.reason or "declared constraints admit no selectable PR"
    else:
        # No verified candidate. ``exhausted`` still reports whether the budget ran out: a run
        # that stopped for lack of budget is resumable, one that finished its steps is not.
        result.status = Status.UNKNOWN
        result.exhausted = budget > 0 and result.evaluations >= budget
        result.deadline_reached = ledger.deadline_reached()
        result.reason = result.reason or "no verified candidate found within the budget"
    result.stop_reason = (
        "deadline" if ledger.deadline_reached() else
        "budget_exhausted" if result.exhausted else "finished"
    )
    if progress is not None:
        progress.stop_reason = result.stop_reason
    # A completed search records its final state; the caller decides whether an exhausted run
    # keeps it as a resume point or a finished run clears it.
    checkpoint("finished")
    return result


# --------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------


@timed("search")
def search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    deadline: Callable[[], bool] | None = None,
    batch: BatchEvaluatorFn | None = None,
    progress: SearchProgress | None = None,
) -> SearchResult:
    """Select the algorithm required by the declared configuration."""
    relations = Relations.from_config(
        config.optimization.relations, snapshot.canonical_ids
    )
    if config.optimization.mode is SearchMode.EXACT:
        from rco.search.prefix import prefix_search

        exact = prefix_search if config.optimization.prefix_pruning else exhaustive_search
        return exact(
            ids,
            snapshot=snapshot,
            config=config,
            evaluate=evaluate,
            relations=relations,
            batch=batch,
            deadline=deadline,
        )
    return adaptive_search(
        ids,
        snapshot=snapshot,
        config=config,
        evaluate=evaluate,
        relations=relations,
        deadline=deadline,
        batch=batch,
        progress=progress,
    )

