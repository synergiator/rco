"""Optimizers: greedy baselines, sound-pruning exact search, and budgeted adaptive search.

The central correctness rule of this module: infeasibility is **not** monotone. A failing
subset tells you about that subset only. Nothing here prunes a superset from a failing subset,
and nothing treats a timeout, flake or infrastructure error as evidence.

Search and verification are kept separate: an evaluator is injected, so every algorithm below
is testable against an in-memory oracle.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from rco.config import OrderingPolicy, RunConfig, SearchMode
from rco.models import (
    Evaluation,
    Snapshot,
    Status,
)

#: Signature of the expensive black-box oracle: ordered candidate -> evaluation.
Evaluator = Callable[[tuple[str, ...]], Evaluation]
#: Deterministic batch form: results come back in submission order, never completion order.
BatchEvaluatorFn = Callable[[list[tuple[str, ...]]], list[Evaluation]]


# --------------------------------------------------------------------------------------
# Declared relations and bounds
# --------------------------------------------------------------------------------------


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


def independent_set_upper_bound(ids: Sequence[str], relations: Relations) -> int:
    """A sound upper bound on selectable PRs under the declared relations.

    ``|R| <= n - nu`` where ``nu`` is the size of a maximum matching in the incompatibility
    graph; a greedy maximal matching is a valid lower bound on ``nu``, so the resulting bound
    is valid (if weaker than the optimum). Exclusions, dependencies and groups subtract
    further by construction: a PR that must be excluded, or whose dependency is excluded,
    cannot be selected.
    """
    candidates = [pr for pr in ids if pr not in relations.must_exclude]
    matched: set[str] = set()
    for left, right in relations.incompatible:
        if left in matched or right in matched:
            continue
        if left in candidates and right in candidates:
            matched.update((left, right))
    blocked = {pr for pr in candidates if pr in relations.must_exclude}
    for dependent, support in relations.dependencies:
        if support in relations.must_exclude:
            blocked.add(dependent)
    total = len(candidates) - len(blocked) - len(matched) // 2
    return max(total, 0)


def unresolved_must_include(relations: Relations, ids: Sequence[str]) -> list[str]:
    present = set(ids)
    return sorted(relations.must_include - present)


# --------------------------------------------------------------------------------------
# Search results
# --------------------------------------------------------------------------------------


@dataclass(slots=True)
class SearchResult:
    status: Status
    incumbent: Evaluation | None = None
    lower_bound: int = 0
    upper_bound: int = 0
    evaluations: int = 0
    cache_hits: int = 0
    test_executions: int = 0
    exhausted: bool = False
    reason: str = ""
    notes: list[str] = field(default_factory=list)
    proofs: list[dict[str, Any]] = field(default_factory=list)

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


# --------------------------------------------------------------------------------------
# Candidate generation helpers
# --------------------------------------------------------------------------------------


def permutations_of(
    ids: Sequence[str], budget: int, seed: int, max_size: int = 6
) -> list[tuple[str, ...]]:
    """Deterministic list of orderings to try for one subset.

    Order: canonical, then reversed canonical, then seeded random samples. The reversal is not
    cosmetic — under the ``incremental`` policy the prefix chain decides feasibility, and
    "producer before consumer" is frequently the reverse of canonical order (PR numbers do not
    encode dependencies).

    Permuting a large subset is factorial, so the guard ``max_size`` keeps the canonical order
    only when the subset is too large to permute within the declared guard.
    """
    base = tuple(ids)
    orders: list[tuple[str, ...]] = [base]
    if budget <= 1 or len(ids) <= 1 or len(ids) > max_size:
        return orders

    reversed_order = tuple(reversed(base))
    if len(orders) < budget:
        orders.append(reversed_order)

    pool = sorted({order for order in itertools.permutations(ids)} - set(orders))
    if budget - len(orders) >= len(pool):
        orders.extend(pool)
        return orders[:budget]
    if pool:
        rng = random.Random(f"{seed}:{'|'.join(ids)}")
        sampled = sorted(rng.sample(pool, budget - len(orders)))
        orders.extend(sampled)
    return orders[:budget]


def order_candidates(
    ids: Sequence[str],
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
) -> list[tuple[str, ...]]:
    """All ordered candidates for a subset under the declared ordering policy."""
    canonical = snapshot.canonical(ids)
    if config.optimization.ordering is OrderingPolicy.CANONICAL:
        return [canonical] if relations.admissible(canonical) else []
    unadmissible = [
        order
        for order in permutations_of(
            canonical,
            config.optimization.max_permutations_per_subset,
            config.optimization.seed,
            config.optimization.max_permutation_size,
        )
        if relations.admissible(order)
    ]
    return unadmissible


def evaluate_subset(
    subset: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    evaluate: Evaluator,
    result: SearchResult,
) -> Evaluation | None:
    """Evaluate the orders declared for one subset, stopping at the first PASS.

    Under canonical ordering this is a single evaluation. Under permutation ordering it walks
    the declared order list, so an alternative order can rescue an otherwise failing subset,
    which is the point of that policy. Returns the last evaluation, or ``None`` when the subset
    has no admissible order.
    """
    last: Evaluation | None = None
    for candidate in order_candidates(subset, snapshot, config, relations):
        last = evaluate(candidate)
        result.evaluations += 1
        if last.from_cache:
            result.cache_hits += 1
        if last.passed:
            break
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
) -> SearchResult:
    """FIFO-style greedy: extend the accepted set one PR at a time in ``order``.

    A PR is accepted when the extended candidate verifies. This is the throughput baseline, and
    it is also the first source of a verified incumbent in adaptive search.
    """
    accepted: list[str] = []
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    for pr_id in order:
        if pr_id in relations.must_exclude or pr_id not in ids:
            continue
        trial = [*accepted, pr_id]
        candidates = order_candidates(trial, snapshot, config, relations)
        if not candidates:
            continue
        evaluation = evaluate(candidates[0])
        result.evaluations += 1
        if evaluation.from_cache:
            result.cache_hits += 1
        for extra in candidates[1:]:
            if evaluation.passed:
                break
            evaluation = evaluate(extra)
            result.evaluations += 1
            if evaluation.from_cache:
                result.cache_hits += 1
        if evaluation.passed:
            accepted = list(evaluation.candidate.ordered_ids)
            result.incumbent = evaluation
    if result.incumbent is not None:
        result.lower_bound = len(result.incumbent.candidate.ordered_ids)
    return result


def _baseline_orders(ids: Sequence[str], snapshot: Snapshot) -> dict[str, tuple[str, ...]]:
    """Deterministic alternative orderings used as baselines."""
    by_id = snapshot.by_id
    canonical = snapshot.canonical(ids)
    small_first = tuple(
        sorted(canonical, key=lambda pr: (by_id[pr].changed_lines, by_id[pr].id.zfill(12)))
    )
    few_files_first = tuple(
        sorted(canonical, key=lambda pr: (len(by_id[pr].changed_files), by_id[pr].id.zfill(12)))
    )
    return {
        "fifo": tuple(canonical),
        "small-diff": small_first,
        "low-overlap": few_files_first,
    }


# --------------------------------------------------------------------------------------
# Exhaustive reference (independent of the main search)
# --------------------------------------------------------------------------------------


def parallel_prefetch(
    candidates: Sequence[tuple[str, ...]],
    *,
    evaluate: Evaluator,
    batch: BatchEvaluatorFn | None,
    limit: int,
) -> list[Evaluation]:
    """Evaluate up to ``limit`` candidates, in parallel when a batch evaluator exists.

    Results are returned in submission order, so the caller's decisions never depend on which
    worker finished first. This is the only place concurrency enters the search.
    """
    selected = list(candidates[:limit])
    if not selected:
        return []
    if batch is None or len(selected) == 1:
        return [evaluate(item) for item in selected]
    return batch(selected)


def exhaustive_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    batch: BatchEvaluatorFn | None = None,
) -> SearchResult:
    """Reference optimiser: enumerate every admissible subset, cardinality descending.

    Deliberately simple and unused by the production path. Feasibility is not monotone, so a
    failing subset never excludes its supersets: every size is enumerated. The first passing
    candidate found is optimal because all larger sizes were already covered, and INFEASIBLE is
    claimed only when the whole space produced conclusive failures.

    Under ``permutation`` ordering each subset contributes the orders allowed by
    ``max_permutations_per_subset`` and ``max_permutation_size``; the resulting optimality claim
    is therefore exactness over *that sampled order space*, not over all permutations.
    """
    canonical = snapshot.canonical(ids)
    n = len(canonical)
    if n > config.optimization.exhaustive_limit:
        raise ValueError(
            f"exhaustive reference refuses {n} PRs (limit {config.optimization.exhaustive_limit})"
        )
    result = SearchResult(status=Status.UNKNOWN, upper_bound=n)
    inconclusive = False
    for size in range(n, 0, -1):
        level: list[tuple[str, ...]] = []
        for subset in itertools.combinations(canonical, size):
            if not relations.admissible(subset):
                continue
            # Under permutation ordering every explored order of the subset is a distinct
            # candidate; under canonical ordering there is exactly one.
            level.extend(order_candidates(subset, snapshot, config, relations))
        if not level:
            continue
        # Level-synchronous: the whole cardinality level is evaluated as one ordered batch.
        probes = parallel_prefetch(
            level, evaluate=evaluate, batch=batch, limit=len(level)
        )
        for probe in probes:
            result.evaluations += 1
            if probe.from_cache:
                result.cache_hits += 1
            if probe.passed:
                result.incumbent = probe
                result.lower_bound = size
                result.upper_bound = size
                result.status = Status.OPTIMAL
                result.reason = f"exhaustive sweep found a passing candidate of size {size}"
                return result
            if not probe.conclusive_failure:
                inconclusive = True
                result.notes.append(
                    f"candidate {probe.candidate.ordered_ids} returned {probe.outcome}; "
                    "this is not evidence of infeasibility"
                )
    result.lower_bound = 0
    if inconclusive:
        result.status = Status.UNKNOWN
        result.upper_bound = n
        result.reason = (
            "no admissible subset verified, but at least one candidate failed inconclusively, "
            "so infeasibility is not proven"
        )
        return result
    result.status = Status.INFEASIBLE
    result.upper_bound = 0
    result.reason = "every admissible non-empty subset failed conclusively"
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
) -> tuple[str, ...]:
    """Minimise an observed failing set, keeping a conclusive failure at every step.

    The output is not a proven universally-incompatible group; it is evidence that "this exact
    set fails in the declared orders". It is recorded as a no-good over exactly that set.
    """
    current = list(snapshot.canonical(failing))
    probes = 0
    chunk = max(len(current) // 2, 1)
    while len(current) > 1 and probes < max_probes:
        found = False
        for start in range(0, len(current), chunk):
            without = [
                pr for index, pr in enumerate(current) if not (start <= index < start + chunk)
            ]
            if not without:
                continue
            probe = evaluate(snapshot.canonical(without))
            probes += 1
            result.evaluations += 1
            if probe.from_cache:
                result.cache_hits += 1
            if probe.conclusive_failure:
                current = without
                found = True
                break
        if not found:
            if chunk == 1:
                break
            chunk = max(chunk // 2, 1)
    return tuple(current)


def adaptive_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    deadline: Callable[[], bool] | None = None,
    batch: BatchEvaluatorFn | None = None,
) -> SearchResult:
    """Budgeted search: verified incumbent first, then bounded improvement attempts.

    Milestone 1 scope: whole-set probe, greedy incumbents over alternative orders, seeded
    random subsets and delta-debugging evidence. No constraint solver and no proof of
    optimality beyond what conclusive evidence supports.
    """
    canonical = list(snapshot.canonical(ids))
    n = len(canonical)
    budget = config.optimization.max_evaluations or 0
    result = SearchResult(
        status=Status.UNKNOWN, upper_bound=independent_set_upper_bound(canonical, relations)
    )
    missing = unresolved_must_include(relations, canonical)
    if missing:
        result.status = Status.INFEASIBLE
        result.upper_bound = 0
        result.reason = f"must-include PRs are not eligible: {missing}"
        return result

    def spent() -> bool:
        if budget and result.evaluations >= budget:
            return True
        return bool(deadline and deadline())

    # 1. Whole eligible set first: a pass here is optimal under the declared policy.
    whole = [pr for pr in canonical if pr not in relations.must_exclude]
    if whole and relations.admissible(whole) and not spent():
        probe = evaluate_subset(
            whole,
            snapshot=snapshot,
            config=config,
            relations=relations,
            evaluate=evaluate,
            result=result,
        )
        if probe is not None and probe.passed:
            result.incumbent = probe
            result.lower_bound = len(probe.candidate.ordered_ids)
            result.upper_bound = result.lower_bound
            result.status = Status.OPTIMAL
            result.reason = "the entire eligible set verified"
            return result
        if probe is not None and probe.conclusive_failure and len(whole) > 1:
            result.notes.append(
                "whole-set probe failed conclusively in every declared order; feasibility is "
                "not monotone, so no subset is excluded by this observation"
            )
            minimised = delta_debug(
                whole, evaluate=evaluate, snapshot=snapshot, config=config, result=result
            )
            result.proofs.append(
                {
                    "kind": "observed_failure",
                    "prs": list(minimised),
                    "scope": "this exact set in the declared orders",
                    "excludes": "exactly this assignment",
                }
            )

    # 2. Greedy incumbents over deterministic alternative orderings.
    for name, order in _baseline_orders(whole or canonical, snapshot).items():
        if spent():
            break
        greedy = greedy_prefix_search(
            whole or canonical,
            snapshot=snapshot,
            order=order,
            config=config,
            evaluate=evaluate,
            relations=relations,
        )
        result.evaluations += greedy.evaluations
        result.cache_hits += greedy.cache_hits
        if greedy.incumbent and (
            result.incumbent is None
            or len(greedy.incumbent.candidate.ordered_ids)
            > len(result.incumbent.candidate.ordered_ids)
        ):
            result.incumbent = greedy.incumbent
            result.notes.append(f"incumbent improved by {name} greedy")

    # 3. Seeded random subsets, largest first, to escape greedy local optima. Subsets are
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
        if spent():
            break
        probe = evaluate_subset(
            subset,
            snapshot=snapshot,
            config=config,
            relations=relations,
            evaluate=evaluate,
            result=result,
        )
        if probe is not None and probe.passed:
            size = len(probe.candidate.ordered_ids)
            if size > result.lower_bound:
                result.incumbent = probe
                result.lower_bound = size
                result.notes.append("incumbent improved by seeded random subset")

    # 4. Repair-by-inclusion around the incumbent: try adding each excluded PR, one inclusion
    # level at a time so an accepted addition is visible to the next level.
    while result.incumbent is not None and not spent():
        chosen = list(result.incumbent.candidate.ordered_ids)
        excluded = [
            pr for pr in canonical if pr not in chosen and pr not in relations.must_exclude
        ]
        if not excluded:
            break
        improved = False
        for pr in excluded:
            if spent():
                break
            probe = evaluate_subset(
                [*chosen, pr],
                snapshot=snapshot,
                config=config,
                relations=relations,
                evaluate=evaluate,
                result=result,
            )
            if probe is not None and probe.passed:
                size = len(probe.candidate.ordered_ids)
                if size > result.lower_bound:
                    result.incumbent = probe
                    result.lower_bound = size
                    chosen = list(probe.candidate.ordered_ids)
                    improved = True
                    result.notes.append(f"incumbent improved by inclusion of {pr}")
        if not improved:
            break

    # 5. Status and bounds.
    if result.incumbent is not None:
        result.lower_bound = len(result.incumbent.candidate.ordered_ids)
    if result.lower_bound == result.upper_bound and result.incumbent is not None:
        result.status = Status.OPTIMAL
        result.reason = "certified bound met by a verified incumbent"
    elif result.incumbent is not None:
        exhausted = budget > 0 and result.evaluations >= budget
        result.status = Status.BUDGET_EXHAUSTED if exhausted else Status.FEASIBLE
        result.exhausted = exhausted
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
        result.status = Status.UNKNOWN
        result.reason = result.reason or "no verified candidate found within the budget"
    return result


# --------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------


def search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    deadline: Callable[[], bool] | None = None,
    batch: BatchEvaluatorFn | None = None,
) -> SearchResult:
    """Select the algorithm required by the declared configuration."""
    relations = Relations.from_config(
        config.optimization.relations, snapshot.canonical_ids
    )
    if config.optimization.mode is SearchMode.EXACT:
        return exhaustive_search(
            ids,
            snapshot=snapshot,
            config=config,
            evaluate=evaluate,
            relations=relations,
            batch=batch,
        )
    return adaptive_search(
        ids,
        snapshot=snapshot,
        config=config,
        evaluate=evaluate,
        relations=relations,
        deadline=deadline,
        batch=batch,
    )

