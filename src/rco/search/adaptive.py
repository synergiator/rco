"""Bounded adaptive large-neighborhood proposals. Never used to certify a constraint."""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterable, Sequence
from itertools import islice
from typing import Protocol

from rco.config import RunConfig, VerificationPolicy
from rco.errors import RunError
from rco.interaction import InteractionGraph
from rco.models import Evaluation, Snapshot
from rco.optimization import (
    BudgetLedger,
    Evaluator,
    Relations,
    SearchResult,
    _theoretical_order_space,
    iter_order_candidates,
)
from rco.profiling import timed

type Order = tuple[str, ...]
type Observations = list[tuple[int, bool]]


class ProposalSource(Protocol):
    """External proposers have no access to the evaluator, proof model or budget."""

    def suggest(self, incumbent: Order, rng: random.Random) -> Iterable[Order]: ...


@timed("posterior")
def posterior(masks: list[int], samples: Observations) -> list[tuple[float, float]]:
    """Beta(1,1) prior with fractional observation counts weighted by Jaccard similarity.

    Use a fourth-power kernel to localize observations. A ranking heuristic only: overlapping
    samples are correlated, so these variances are not calibrated confidence intervals.
    """
    estimates = []
    for query in masks:
        alpha = beta = 1.0
        for mask, passed in samples:
            similarity = (query & mask).bit_count() / max(1, (query | mask).bit_count())
            weight = (similarity * similarity) * (similarity * similarity)
            if passed:
                alpha += weight
            else:
                beta += weight
        total = alpha + beta
        estimates.append((alpha / total, math.sqrt(alpha * beta / (total * total * (total + 1)))))
    return estimates


@timed("posterior")
def rust_posterior(masks: list[int], samples: Observations) -> list[tuple[float, float]]:
    """One packed little-endian batch per call, including arbitrary-width Python integers."""
    try:
        from rco_rank_native import posterior as native
    except ImportError as exc:
        raise RunError(
            "Rust scoring requested but rco-rank-native is missing. "
            "Build native/ranking or select adaptive.scorer: python"
        ) from exc
    bits = max(max(masks, default=0), max((m for m, _ in samples), default=0)).bit_length()
    width = max(1, (bits + 63) // 64) * 8
    return native(
        b"".join(m.to_bytes(width, "little") for m in masks),
        b"".join(m.to_bytes(width, "little") for m, _ in samples),
        bytes(label for _, label in samples),
        width,
    )


class Ranking:
    def __init__(
        self, snapshot: Snapshot, config: RunConfig, graph: InteractionGraph | None = None
    ) -> None:
        self.rank = {pr: i for i, pr in enumerate(snapshot.canonical_ids)}
        self.lines = {pr.id: max(0, pr.changed_lines) for pr in snapshot.prs}
        self.total = max(1, sum(self.lines.values()))
        self.incremental = config.verification.policy is VerificationPolicy.INCREMENTAL
        self.options = config.optimization.adaptive
        # A local overlap raises the cost of the query, never its proof status. Index
        # only shared hunks so a common build file alone does not penalize the pool.
        self.hunks: dict[str, set[str]] = {}
        if graph and self.options.overlap_cost:
            for edge in graph.edges:
                if edge.kind == "shared_hunk":
                    self.hunks.setdefault(edge.left, set()).add(edge.right)
        self.samples: Observations = []
        self.seen: set[Order] = set()

    def mask(self, order: Order) -> int:
        # Membership plus an ordered position quartile. Linear feature space in queue size.
        value = 0
        for pos, pr in enumerate(order):
            offset = self.rank[pr] * 5
            value |= (1 | (2 << (4 * pos // len(order)))) << offset
        return value

    def observe(self, item: Evaluation) -> None:
        order = item.candidate.ordered_ids
        if order not in self.seen and (item.passed or item.conclusive_failure):
            self.samples.append((self.mask(order), item.passed))
        self.seen.add(order)

    def estimates(self, pool: list[Order]) -> list[tuple[float, float]]:
        if not self.options.bayesian:
            return [(1.0, 0.0)] * len(pool)
        scorer = rust_posterior if self.options.scorer == "rust" else posterior
        return scorer([self.mask(o) for o in pool], self.samples)

    def cost(self, order: Order) -> float:
        # Deterministic work estimate, never elapsed worker time (including on resume).
        cost = 1 + sum(self.lines[p] for p in order) / self.total
        if self.hunks:
            selected = set(order)
            if any(
                p in selected and not selected.isdisjoint(peers)
                for p, peers in self.hunks.items()
            ):
                cost *= 1 + self.options.overlap_cost
        if self.incremental:
            cost *= math.sqrt(len(order))
        return cost

    def choose(self, pool: list[Order], lower: int) -> Order:
        if not self.options.bayesian:
            return max(pool, key=len)
        estimates = self.estimates(pool)

        def score(i: int) -> float:
            order = pool[i]
            mean, uncertainty = estimates[i]
            cost = self.cost(order)
            gain = max(0, len(order) - lower)
            return (gain * mean + self.options.exploration * uncertainty) / cost

        return pool[max(range(len(pool)), key=score)]


def repair(chosen: set[str], relations: Relations) -> set[str]:
    """Close chains and all-or-nothing groups to a fixed point before admissibility checks."""
    chosen.update(relations.must_include)
    while True:
        before = len(chosen)
        for dependent, support in relations.dependencies:
            if dependent in chosen:
                chosen.add(support)
        for group in relations.groups:
            if not chosen.isdisjoint(group):
                chosen.update(group)
        if len(chosen) == before:
            return chosen


def neighbor(
    operator: str,
    incumbent: Order,
    ids: Order,
    graph: InteractionGraph,
    rng: random.Random,
) -> set[str]:
    current = set(incumbent)
    missing = [pr for pr in ids if pr not in current]
    if operator == "restart":
        return set(rng.sample(ids, rng.randint(1, len(ids))))
    if operator == "cluster":
        pivot = rng.choice(missing or ids)
        linked = set(graph.neighbors(pivot))
        current.difference_update(linked)
        current.add(pivot)
        missing = [pr for pr in missing if pr != pivot and pr not in linked]
    elif operator == "exchange" and incumbent:
        remove = rng.randint(1, max(1, len(incumbent) // 2))
        current.difference_update(rng.sample(incumbent, remove))
    if missing:
        target = max(1, len(incumbent) - len(current) + rng.randint(1, 3))
        current.update(rng.sample(missing, min(target, len(missing))))
    return current


@timed("adaptive_neighborhood")
def explore(
    *,
    snapshot: Snapshot,
    config: RunConfig,
    relations: Relations,
    ids: Sequence[str],
    graph: InteractionGraph,
    evaluate: Evaluator,
    ledger: BudgetLedger,
    result: SearchResult,
    ranking: Ranking,
    checkpoint: Callable[[str], None],
    source: ProposalSource | None = None,
) -> None:
    options = config.optimization.adaptive
    if source is None and options.sampler != "off":
        from rco.search.qubo import QuboSource, anneal, build_qubo, qaoa

        source = QuboSource(
            build_qubo(tuple(ids), relations),
            qaoa if options.sampler == "qaoa" else anneal,
            options.width,
        )
    rng = random.Random(config.optimization.seed)
    universe = tuple(pr for pr in ids if pr not in relations.must_exclude)
    allowed = set(universe)
    operators = ("grow", "exchange", "cluster", "restart")
    weights = dict.fromkeys(operators, 1.0)
    stats = result.adaptive
    stats["sampler"] = options.sampler
    stats.update(
        trials=0,
        improvements=0,
        operators={},
        weights=weights,
        scorer=options.scorer if options.bayesian else "size",
    )
    pool: dict[Order, str] = {}

    def add(raw: Iterable[str], kind: str) -> None:
        subset = repair(set(raw), relations)
        if not subset or not subset <= allowed or not relations.admissible(subset):
            return
        for order in iter_order_candidates(subset, snapshot, config, relations):
            if ledger.deadline_reached() or len(pool) >= options.width:
                break
            if order not in ranking.seen and order not in pool:
                pool[order] = kind
                break

    for _ in range(options.rounds):
        if not universe or ledger.exhausted() or result.lower_bound >= result.upper_bound:
            break
        pool.clear()
        if source is not None:
            for proposal in islice(source.suggest(result.selected, rng), options.width):
                if ledger.deadline_reached() or len(pool) >= max(1, options.width // 2):
                    break
                add(proposal, "external")
        for _draw in range(options.width * 4):
            if ledger.deadline_reached() or len(pool) >= options.width:
                break
            kind = rng.choices(operators, weights=list(weights.values()), k=1)[0]
            add(neighbor(kind, result.selected, universe, graph, rng), kind)
        if not pool or ledger.exhausted():
            break
        order = ranking.choose(list(pool), result.lower_bound)
        kind = pool[order]
        checkpoint("adaptive:" + kind)
        item = ledger.submit(evaluate, order)
        if item is None:
            break
        result.order_space.record(1, _theoretical_order_space(order, snapshot, config, relations))
        stats["trials"] += 1
        stats["operators"][kind] = stats["operators"].get(kind, 0) + 1
        gain = len(order) - result.lower_bound
        if result.adopt(item):
            stats["improvements"] += 1
        if kind in weights and (item.passed or item.conclusive_failure):
            reward = 1 + max(0, gain) if item.passed else 0
            weights[kind] = max(0.1, 0.75 * weights[kind] + 0.25 * reward)
    stats["observations"] = len(ranking.samples)
