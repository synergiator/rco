"""Bound the exact sweep by certified *ordered* integration prefixes.

Keep the reference algorithm independent. We filter the existing lazy order generator rather
than generating a new set of permutations, so even seeded, capped domains stay identical.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

from rco.config import BoundSource, RunConfig, VerificationPolicy
from rco.models import Evaluation, Outcome, Snapshot, Status
from rco.optimization import (
    BatchEvaluatorFn,
    BoundAssessment,
    BudgetLedger,
    Evaluator,
    Relations,
    SearchResult,
    _theoretical_order_space,
    checked_evaluator,
    evaluate_batches,
    iter_order_candidates,
)

type Order = tuple[str, ...]


def certified_prefix(item: Evaluation, config: RunConfig) -> Order:
    """Require positive, consistent evidence from a physical call in this run.

    Older cached records may carry only the last attempt's prefix. Never infer a prefix
    from a final gate failure or a text diagnostic. The runner checks agreement across retries.
    """
    order = item.candidate.ordered_ids
    if (
        item.from_cache
        or not item.conclusive_failure
        or item.attempt_outcomes != (str(item.outcome),) * config.verification.attempts
        or not config.backend_pinned_image()
    ):
        return ()
    if item.outcome is Outcome.MERGE_CONFLICT:
        states = item.merge_states
        if not states or not states[-1].get("conflict_files") or states[-1].get("ok") is not False:
            return ()
        if any(s.get("ok") is not True for s in states[:-1]):
            return ()
        prefix = tuple(s.get("pr_id") for s in states)
        if states[-1].get("step") != len(prefix):
            return ()
    elif config.verification.policy is VerificationPolicy.INCREMENTAL:
        prefix = item.failed_prefix
        if (
            item.failed_prefix_step != len(prefix)
            or len(prefix) >= len(order)
            or not item.result_sha
            or not item.tree_sha
        ):
            return ()
    else:
        return ()
    return prefix if prefix and order[: len(prefix)] == prefix else ()


@dataclass
class PrefixCuts:
    children: dict[str, PrefixCuts] = field(default_factory=dict)
    proof: dict | None = None

    def observe(self, item: Evaluation, config: RunConfig, result: SearchResult) -> None:
        prefix = certified_prefix(item, config)
        if not prefix:
            return
        node = self
        for pr in prefix:
            node = node.children.setdefault(pr, PrefixCuts())
        if node.proof is None:
            node.proof = {
                "kind": "ordered_prefix",
                "prs": list(prefix),
                "scope": "orders beginning with this exact integration sequence",
                "prefix": list(prefix),
                "source_order": list(item.candidate.ordered_ids),
                "outcome": str(item.outcome),
                "policy": str(config.verification.policy),
                "attempts": item.attempt,
                "tree": item.tree_sha,
                "commit": item.result_sha,
                "pruned": 0,
            }
            result.proofs.append(node.proof)

    def excludes(self, order: Order) -> bool:
        node = self
        for pr in order:
            if pr not in node.children:
                return False
            node = node.children[pr]
            if node.proof and (
                len(order) > len(node.proof["prefix"]) or node.proof["outcome"] == "MERGE_CONFLICT"
            ):
                node.proof["pruned"] += 1
                return True
        return False


def prefix_search(
    ids: Sequence[str],
    *,
    snapshot: Snapshot,
    config: RunConfig,
    evaluate: Evaluator,
    relations: Relations,
    batch: BatchEvaluatorFn | None = None,
    deadline: Callable[[], bool] | None = None,
) -> SearchResult:
    canonical = snapshot.canonical(ids)
    n = len(canonical)
    if n > config.optimization.exhaustive_limit:
        raise ValueError(
            f"prefix search refuses {n} PRs (limit {config.optimization.exhaustive_limit})"
        )
    result = SearchResult(status=Status.UNKNOWN, upper_bound=n)
    ledger = BudgetLedger(config.optimization.max_evaluations or 0, deadline, result)
    cuts = PrefixCuts()
    evaluate = checked_evaluator(evaluate)
    open_size = 0

    def level(size: int) -> Iterator[Order]:
        for subset in itertools.combinations(canonical, size):
            if ledger.deadline_reached():
                return
            if not relations.admissible(subset):
                continue
            theoretical = _theoretical_order_space(subset, snapshot, config, relations)
            count = 0
            try:
                for order in iter_order_candidates(subset, snapshot, config, relations):
                    if ledger.deadline_reached():
                        return
                    count += 1
                    if not cuts.excludes(order):
                        yield order
            finally:
                result.order_space.record(count, theoretical)

    for size in range(n, 0, -1):
        orders = level(size)
        interrupted = False
        while not ledger.exhausted():
            width = min(
                config.optimization.workers, ledger.remaining() or config.optimization.workers
            )
            chunk = list(itertools.islice(orders, width))
            if not chunk:
                break
            probes = evaluate_batches(
                chunk,
                evaluate=evaluate,
                batch=batch,
                ledger=ledger,
                batch_size=width,
                result=result,
            )
            for _, item in probes:
                if item.passed:
                    if result.incumbent is None:
                        result.adopt(item)
                elif item.conclusive_failure:
                    cuts.observe(item, config, result)
                else:
                    open_size = max(open_size, size)
            if result.incumbent or len(probes) < len(chunk):
                interrupted = len(probes) < len(chunk)
                break
            if len(chunk) < width:
                break
        orders.close()
        if result.incumbent:
            result.upper_bound = max(size, open_size)
            if open_size <= size:
                result.mark_optimal(
                    "all larger generated orders failed or have a certified ordered prefix",
                    config=config,
                )
            else:
                result.status = Status.FEASIBLE
                result.reason = f"cardinality {open_size} remains inconclusive"
            break
        if interrupted or ledger.exhausted():
            result.exhausted = bool(ledger.limit and ledger.logical >= ledger.limit)
            result.deadline_reached = ledger.deadline_reached()
            result.reason = "prefix sweep interrupted with unvisited orders"
            result.upper_bound = max(size, open_size)
            break
    else:
        result.upper_bound = open_size
        if open_size:
            result.reason = "inconclusive orders remain"
        else:
            result.status = Status.INFEASIBLE
            result.reason = "every generated non-empty order failed or has a certified prefix"
    result.bound = BoundAssessment(
        source=BoundSource.EXHAUSTIVE,
        value=result.upper_bound,
        detail="descending cardinality with ordered prefix certificates",
    )
    return result
