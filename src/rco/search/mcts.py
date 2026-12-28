"""Experimental ordered-prefix MCTS with a disposable planning tree.

Only the single selected order reaches the budget ledger. Permanent statistics come
from the same real observations used by the rest of the optimizer. Virtual visits and
rewards are never observations, witnesses, constraints or certificates.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from itertools import islice

from rco.config import MCTSConfig, RunConfig
from rco.interaction import InteractionGraph
from rco.models import Evaluation, Outcome, Snapshot
from rco.optimization import (
    BudgetLedger,
    Evaluator,
    Relations,
    SearchResult,
    _theoretical_order_space,
    iter_order_candidates,
)
from rco.profiling import timed
from rco.search.adaptive import Order, Ranking, repair


def blocking_step(item: Evaluation) -> int | None:
    """An advisory repair hint. Do not infer this from an arbitrary failed subset."""
    order = item.candidate.ordered_ids
    if item.outcome is Outcome.MERGE_CONFLICT:
        states = item.merge_states
        if (
            states
            and states[-1].get("conflict_files")
            and states[-1].get("ok") is False
            and tuple(s.get("pr_id") for s in states) == order[: len(states)]
        ):
            return len(states)
    if item.outcome in (Outcome.TEST_FAILURE, Outcome.BUILD_FAILURE):
        prefix = item.failed_prefix
        if prefix and len(prefix) < len(order) and prefix == order[: len(prefix)]:
            return len(prefix)
    return None


@dataclass(slots=True)
class Prefix:
    """Run-local ordered prefix statistics. Never used to skip an evaluation."""

    children: dict[str, Prefix] = field(default_factory=dict)
    visits: int = 0
    passes: int = 0
    blocked: bool = False


class History:
    def __init__(self) -> None:
        self.root = Prefix()
        self.blockers: list[str] = []
        self.failure: Order = ()
        self.step: int | None = None
        self.nodes = 0
        self.hits = 0
        self.recent_failures = 0

    def observe(self, item: Evaluation, step: int | None) -> None:
        if not (item.passed or item.conclusive_failure):
            return
        order = item.candidate.ordered_ids
        if step is not None and not 1 <= step <= len(order):
            step = None
        if item.passed:
            self.recent_failures = 0
            step = None
        else:
            self.recent_failures += 1
            self.failure, self.step = order, step
            if step and order[step - 1] not in self.blockers:
                self.blockers.append(order[step - 1])
        node = self.root
        for pr in order[:step]:
            if pr not in node.children:
                node.children[pr] = Prefix()
                self.nodes += 1
            node = node.children[pr]
            node.visits += 1
            node.passes += int(item.passed)
            if item.passed:
                node.blocked = False
        if step:
            node.blocked = True

    def prior(self, order: Order) -> float:
        """Shrink prefix success estimates toward neutral. Even a blocked path stays legal."""
        node = self.root
        for pr in order:
            if pr not in node.children:
                break
            node = node.children[pr]
            self.hits += 1
            if node.blocked:
                return 0.1
        return 0.75 + 0.5 * (1 + node.passes) / (2 + node.visits)


@dataclass(slots=True)
class Node:
    # Indices into this round's legal completions, highest predicted utility first.
    indices: list[int]
    depth: int = 0
    visits: int = 0
    value: float = 0.0
    children: list[Node] = field(default_factory=list)
    branches: list[list[int]] = field(default_factory=list)

    def partition(self, pool: list[Order]) -> None:
        # Compress forced runs. STOP (None) distinguishes a complete order from its extensions.
        while True:
            groups: dict[str | None, list[int]] = {}
            for i in self.indices:
                key = pool[i][self.depth] if self.depth < len(pool[i]) else None
                groups.setdefault(key, []).append(i)
            if len(groups) > 1:
                self.branches = list(groups.values())
                return
            if not groups or None in groups:
                raise ValueError("A branching node needs distinct completions")
            self.depth += 1

    def descend(self, pool: list[Order], options: MCTSConfig) -> tuple[Node, bool]:
        if not self.branches:
            self.partition(pool)
        limit = math.ceil(options.widening * math.sqrt(self.visits + 1))
        if len(self.children) < min(limit, len(self.branches)):
            child = Node(self.branches[len(self.children)], self.depth + 1)
            self.children.append(child)
            return child, True

        def uct(child: Node) -> float:
            return child.value / child.visits + options.exploration * math.sqrt(
                math.log(self.visits + 1) / child.visits
            )

        return max(self.children, key=uct), False


@timed("mcts_plan")
def plan(
    pool: list[Order],
    scores: list[float],
    options: MCTSConfig,
    rng: random.Random,
    deadline: Callable[[], bool],
    stats: dict,
) -> Order | None:
    """Sample legal suffixes from a soft policy and back up their expected utility."""
    root = Node(sorted(range(len(pool)), key=scores.__getitem__, reverse=True))
    if not options.simulations or len(pool) == 1:
        return pool[root.indices[0]]
    for _ in range(options.simulations):
        if deadline():
            return None
        path = [root]
        while len(path[-1].indices) > 1:
            child, expanded = path[-1].descend(pool, options)
            path.append(child)
            if expanded:
                stats["expansions"] += 1
                break
        indices = path[-1].indices
        chosen = rng.choices(indices, weights=[0.02 + scores[i] for i in indices], k=1)[0]
        for node in path:
            node.visits += 1
            node.value += scores[chosen]
        stats["simulations"] += 1
        stats["max_decisions"] = max(stats["max_decisions"], len(path) - 1)
    # Robust child at each branching point. Ties use value, then stable expansion order.
    node = root
    while node.children:
        node = max(node.children, key=lambda child: (child.visits, child.value))
    return pool[node.indices[0]]


def proposals(
    ids: Order,
    selected: Order,
    history: History,
    graph: InteractionGraph,
    rng: random.Random,
) -> Iterable[Iterable[str]]:
    """Stochastic completions around failed prefixes, the incumbent and unrelated restarts."""
    if history.step:
        failed, index = history.failure, history.step - 1
        yield failed[:index] + failed[index + 1 :]
        yield failed[:index]
    blocked = set(history.blockers)
    yield [p for p in ids if p not in blocked]
    current = set(selected)
    missing = [p for p in ids if p not in current]
    shrink = min(5, history.recent_failures // 2)
    span = max(1, (len(ids) - len(current)) // (2**shrink))
    while True:
        kind = rng.randrange(4)
        if kind == 0 and history.failure:
            n = len(history.failure)
            yield rng.sample(history.failure, max(1, n - rng.randint(1, max(1, n // 3))))
        elif kind == 1:
            # Shared files are a risk signal only. Other draws may include both endpoints.
            shuffled = list(ids)
            rng.shuffle(shuffled)
            chosen: set[str] = set()
            for pr in shuffled:
                if pr not in blocked and all(
                    e.left not in chosen and e.right not in chosen for e in graph.edges_of(pr)
                ):
                    chosen.add(pr)
            yield chosen
        elif kind == 2 and selected and missing:
            remove = rng.randint(0, min(len(selected), max(1, len(missing) // 2)))
            keep = rng.sample(selected, len(selected) - remove)
            yield keep + rng.sample(missing, min(len(missing), remove + rng.randint(1, span)))
        else:
            size = rng.randint(1, min(len(ids), len(current) + span))
            yield rng.sample(ids, size)


def pool_for_round(
    ids: Order,
    selected: Order,
    history: History,
    graph: InteractionGraph,
    rng: random.Random,
    relations: Relations,
    snapshot: Snapshot,
    config: RunConfig,
    ranking: Ranking,
    deadline: Callable[[], bool],
    target: int | None = None,
) -> list[Order]:
    width = config.optimization.mcts.width
    allowed = set(ids)
    pool: dict[Order, None] = {}
    seen: set[frozenset[str]] = set()
    # Optional safeguard changes only the seed set. Hard dependencies always take priority.
    draws = (
        (rng.sample(ids, target) for _ in range(4 * width))
        if target
        else proposals(ids, selected, history, graph, rng)
    )
    for raw in islice(draws, 4 * width):
        if deadline() or len(pool) >= width:
            break
        subset = frozenset(repair(set(raw), relations))
        if (
            not subset
            or subset in seen
            or not subset <= allowed
            or not relations.admissible(subset)
        ):
            continue
        seen.add(subset)
        # Reuse the declared order generator, including its original guided-order graph.
        orders = iter_order_candidates(subset, snapshot, config, relations)
        for order in islice(orders, min(width, 8)):
            if deadline() or len(pool) >= width:
                break
            if order not in ranking.seen:
                pool[order] = None
    return list(pool)


def utilities(
    pool: list[Order],
    lower: int,
    n: int,
    ranking: Ranking,
    history: History,
) -> list[float]:
    estimates = ranking.estimates(pool)
    scores = []
    for order, (mean, deviation) in zip(pool, estimates, strict=True):
        size = len(order)
        gain = (0.25 * size + 0.75 * max(0, size - lower)) / n
        probability = min(1.0, mean + ranking.options.exploration * deviation)
        cost = ranking.cost(order)
        if ranking.incremental:
            cost /= math.sqrt(n)
        scores.append(gain * probability * history.prior(order) / cost)
    return scores


@timed("mcts_stage")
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
    history: History,
    checkpoint: Callable[[str], None],
) -> None:
    options = config.optimization.mcts
    universe = tuple(pr for pr in ids if pr not in relations.must_exclude)
    # Separate streams keep the flat comparison matched for identical histories.
    draws = random.Random(f"propose:{config.optimization.seed}")
    simulations = random.Random(f"rollout:{config.optimization.seed}")
    stats = result.mcts
    stats.update(
        method="mcts" if options.simulations else "flat",
        trials=0,
        simulations=0,
        expansions=0,
        max_decisions=0,
        proposals=0,
        improvements=0,
        halving_trials=0,
        scorer=ranking.options.scorer if ranking.options.bayesian else "size",
    )
    for _ in range(options.rounds):
        if not universe or ledger.exhausted() or result.lower_bound >= result.upper_bound:
            break
        target = None
        threshold = options.halving_after
        if threshold and not result.selected and history.recent_failures >= threshold:
            # Seek a first witness. Each conclusive miss halves the target again.
            target = max(1, len(universe) >> (history.recent_failures - threshold + 1))
        pool = pool_for_round(
            universe,
            result.selected,
            history,
            graph,
            draws,
            relations,
            snapshot,
            config,
            ranking,
            ledger.deadline_reached,
            target,
        )
        if not pool or ledger.exhausted():
            break
        stats["proposals"] += len(pool)
        scores = utilities(pool, result.lower_bound, len(universe), ranking, history)
        order = plan(pool, scores, options, simulations, ledger.deadline_reached, stats)
        if order is None or ledger.exhausted():
            break
        checkpoint("mcts")
        item = ledger.submit(evaluate, order)
        if item is None:
            break
        result.order_space.record(1, _theoretical_order_space(order, snapshot, config, relations))
        stats["trials"] += 1
        stats["halving_trials"] += int(target is not None)
        if result.adopt(item):
            stats["improvements"] += 1
    stats.update(prefix_nodes=history.nodes, prefix_hits=history.hits)
