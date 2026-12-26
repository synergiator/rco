"""Stable benchmark adapter interface and the five mandatory baseline algorithms.
Adapters share snapshot, evaluation semantics, relations, seed, ordering and budget accounting.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from rco.benchmarks import fixtures as fx
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot
from rco.optimization import (
    BudgetLedger,
    Evaluator,
    Relations,
    SearchResult,
    adaptive_search,
    exhaustive_search,
    greedy_prefix_search,
)
from rco.search.beam import BeamResult, random_search
from rco.solver import cp_sat_available

ALGORITHMS: tuple[str, ...] = ("fifo", "greedy-small", "random", "exact", "adaptive")
CACHE_MODES: tuple[str, ...] = ("cold", "warm")

@dataclass(slots=True)
class AdapterContext:
    """Inputs shared by every algorithm adapter for one benchmark row."""

    case_id: str
    fixture: Mapping[str, Any]
    snapshot: Snapshot
    ids: tuple[str, ...]
    config: RunConfig
    evaluate: Evaluator
    relations: Relations
    budget: int
    seed: int
    ordering: str
    cache_mode: str | None = None
    cache_hits: int = 0
    details: dict[str, Any] = field(default_factory=dict)

class AlgorithmAdapter(Protocol):
    """Stable interface: a named algorithm consuming one :class:`AdapterContext`."""

    name: str

    def run(self, context: AdapterContext) -> SearchResult | BeamResult: ...

@dataclass(frozen=True, slots=True)
class _CallableAdapter:
    name: str
    runner: Callable[[AdapterContext], SearchResult | BeamResult]

    def run(self, context: AdapterContext) -> SearchResult | BeamResult:
        return self.runner(context)

def _finish_budgeted(result: SearchResult, ledger: BudgetLedger) -> SearchResult:
    result.evaluations = ledger.logical
    result.physical_evaluations = ledger.physical
    result.cache_hits = ledger.cache_hits
    result.replayed = ledger.replays
    result.exhausted = bool(ledger.limit and ledger.logical >= ledger.limit)
    if result.exhausted and result.stop_reason in ("", "finished"):
        result.stop_reason = "budget_exhausted"
    return result

def _greedy_prefix(context: AdapterContext, order: tuple[str, ...]) -> SearchResult:
    ledger = BudgetLedger(limit=context.budget)
    result = greedy_prefix_search(
        context.ids, snapshot=context.snapshot, order=order, config=context.config,
        evaluate=context.evaluate, relations=context.relations, ledger=ledger,
    )
    return _finish_budgeted(result, ledger)

def _run_fifo(context: AdapterContext) -> SearchResult:
    return _greedy_prefix(context, context.ids)

def _greedy_small_order(ids: tuple[str, ...], snapshot: Snapshot) -> tuple[str, ...]:
    canonical = snapshot.canonical(ids)
    paths = {path for pr in snapshot.prs for path in set(pr.changed_files)}
    counts = {path: sum(path in pr.changed_files for pr in snapshot.prs) for path in paths}

    def key(pr_id: str) -> tuple[int, int, int, str]:
        pr = snapshot.by_id[pr_id]
        overlap = sum(counts.get(path, 1) - 1 for path in set(pr.changed_files))
        return (pr.changed_lines, overlap, len(pr.changed_files), pr.id)

    return tuple(sorted(canonical, key=key))

def _run_greedy_small(context: AdapterContext) -> SearchResult:
    canonical = context.snapshot.canonical(context.ids)
    order = _greedy_small_order(context.ids, context.snapshot)
    if order == canonical:
        context.details["alias_of"] = "fifo"
        context.details["notes"] = [
            "greedy-small aliases fifo: pinned fixture candidates carry no differentiating "
            "small-diff metadata or file overlaps, and fixture checksums are preserved"
        ]
    else:
        context.details["alias_of"] = None
    return _greedy_prefix(context, order)

def _run_random(context: AdapterContext) -> BeamResult:
    return random_search(
        context.ids, snapshot=context.snapshot, evaluate=context.evaluate,
        relations=context.relations, enabled=True, seed=context.seed,
        samples=context.budget, budget=context.budget,
    )

def _run_exact(context: AdapterContext) -> SearchResult:
    return exhaustive_search(
        context.ids, snapshot=context.snapshot, config=context.config,
        evaluate=context.evaluate, relations=context.relations,
    )

def _run_adaptive(context: AdapterContext) -> SearchResult:
    return adaptive_search(
        context.ids, snapshot=context.snapshot, config=context.config,
        evaluate=context.evaluate, relations=context.relations,
    )

ADAPTERS: dict[str, AlgorithmAdapter] = {
    "fifo": _CallableAdapter("fifo", _run_fifo),
    "greedy-small": _CallableAdapter("greedy-small", _run_greedy_small),
    "random": _CallableAdapter("random", _run_random),
    "exact": _CallableAdapter("exact", _run_exact),
    "adaptive": _CallableAdapter("adaptive", _run_adaptive),
}
REGISTRY = ADAPTERS

OPT_IN_ADAPTERS: dict[str, AlgorithmAdapter] = {
    "bulkpr": _CallableAdapter("bulkpr", _run_fifo),
}

def adapter_names() -> tuple[str, ...]:
    return tuple(ADAPTERS)

def opt_in_adapter_names() -> tuple[str, ...]:
    return tuple(OPT_IN_ADAPTERS)

def get_adapter(name: str) -> AlgorithmAdapter:
    key = name.strip().lower()
    if key == "exhaustive":
        key = "exact"
    if key in ADAPTERS:
        return ADAPTERS[key]
    if key in OPT_IN_ADAPTERS:
        return OPT_IN_ADAPTERS[key]
    raise ValueError(f"unknown benchmark adapter {name!r}")

def snapshot_from_fixture(fixture: Mapping[str, Any]) -> Snapshot:
    case_id = str(fixture["case"])
    prs = tuple(
        PullRequest(
            id=str(candidate["id"]), sha=str(candidate.get("sha", "0" * 40)),
            ref=str(candidate.get("ref", f"refs/heads/pr/{candidate['id']}")),
            changed_files=tuple(sorted(
                candidate.get("changed_files", candidate.get("files", {"file.txt": ""}))
            )),
            changed_lines=int(candidate.get("changed_lines", 1)),
        )
        for candidate in fixture["candidates"]
    )
    return Snapshot(
        repo_path="/synthetic", repo_identity=f"synthetic:{case_id}", base_ref="main",
        base_sha=str(fixture["base"]["sha"]), prs=prs, total_open_prs=len(prs),
        git_version="synthetic",
    )

def _truth_for(fixture: Mapping[str, Any]) -> fx.GroundTruth:
    known = fx.ground_truths()
    case_id = str(fixture.get("case", ""))
    if case_id in known:
        return known[case_id]
    payload = fixture.get("ground_truth") or {}
    return fx.GroundTruth(
        oracle_optimum=payload.get("oracle_optimum"),
        passing_orders=tuple(tuple(order) for order in payload.get("passing_orders", ())),
        inconclusive_orders=tuple(tuple(order) for order in payload.get("inconclusive_orders", ())),
        inconclusive_outcome=payload.get("inconclusive_outcome"),
    )

def _make_evaluator(fixture: Mapping[str, Any], truth: fx.GroundTruth,
                    cache: MutableMapping[str, str], *, read_cache: bool,
                    hits: list[int]) -> Evaluator:
    case_id = str(fixture.get("case", ""))
    passing = set(truth.passing_orders)
    inconclusive = {
        tuple(o): truth.inconclusive_outcome or "UNRESOLVED" for o in truth.inconclusive_orders
    }

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        ordered = tuple(order)
        key = f"{case_id}:{'|'.join(ordered)}"
        if read_cache:
            stored = cache.get(key) or cache.get("|".join(ordered))
            if stored is not None:
                hits[0] += 1
                return Evaluation(Candidate(ordered), Outcome(stored), 0, from_cache=True)
        outcome = inconclusive.get(ordered, "PASS" if ordered in passing else "TEST_FAILURE")
        cache[key] = outcome
        return Evaluation(Candidate(ordered), Outcome(outcome), 0)

    return evaluate

def _row_outcome(fixture: Mapping[str, Any], truth: fx.GroundTruth) -> str:
    if not fixture.get("base", {}).get("passes", True):
        return "UNSUPPORTED"
    return truth.inconclusive_outcome or "PASS"

def _adapter_row(
    adapter: AlgorithmAdapter, context: AdapterContext,
    result: SearchResult | BeamResult, truth: fx.GroundTruth,
) -> dict[str, Any]:
    selected = tuple(getattr(result, "selected", ()) or ())
    lower = int(getattr(result, "lower_bound", len(selected)))
    raw_upper = getattr(result, "upper_bound", None)
    synthesized = raw_upper is None
    upper = max(lower, len(context.ids) if synthesized else int(raw_upper))
    evaluations = int(getattr(result, "evaluations", 0))
    if evaluations > context.budget:
        raise RuntimeError(
            f"adapter {adapter.name!r} reported {evaluations} evaluations over "
            f"budget {context.budget}"
        )
    cache_hits = max(context.cache_hits, int(getattr(result, "cache_hits", 0) or 0))
    cache_mode = context.cache_mode or ("warm" if cache_hits > 0 else "cold")
    status = getattr(result, "status", None)
    status_value = status.value if hasattr(status, "value") else str(status or "UNKNOWN")
    oracle = truth.oracle_optimum
    gap = None if oracle in (None, 0) else round(100.0 * (oracle - lower) / oracle, 4)
    solver_enabled = bool(context.config.optimization.solver.enabled)
    row: dict[str, Any] = {
        "case": context.case_id, "algorithm": adapter.name, "status": status_value,
        "verification_outcome": _row_outcome(context.fixture, truth),
        "selected_ids": list(selected), "lower_bound": lower, "upper_bound": upper,
        "upper_bound_synthesized": synthesized, "oracle_optimum": oracle,
        "oracle_gap_percent": gap, "evaluations": evaluations, "budget": context.budget,
        "cache_hits": cache_hits, "cache_mode": cache_mode, "solver": solver_enabled,
        "solver_enabled": solver_enabled, "solver_available": cp_sat_available(),
        "alias_of": context.details.get("alias_of"),
    }
    if context.details.get("notes"):
        row["notes"] = list(context.details["notes"])
    return row

def execute_adapter(algorithm: str, context: AdapterContext,
                    *, truth: fx.GroundTruth | None = None) -> dict[str, Any]:
    """Run one adapter over a prebuilt context and normalize its result into a report row."""
    adapter = get_adapter(algorithm)
    result = adapter.run(context)
    return _adapter_row(adapter, context, result, truth or _truth_for(context.fixture))

def run_algorithm(
    algorithm: str, fixture: Mapping[str, Any], *, budget: int, seed: int = fx.SMOKE_SEED,
    ordering: str = "canonical", cache: MutableMapping[str, str] | None = None,
    cache_mode: str | None = None, solver: bool | None = None,
) -> dict[str, Any]:
    """Run one baseline algorithm against one fixture at the manifest budget.

    ``solver`` is explicit on every row and defaults to the configuration's on state; callers
    can opt out with ``solver=False``. ``cache_mode`` is ``"cold"``, ``"warm"`` or ``None``.
    """
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ValueError("budget must be a positive integer")
    if ordering not in {"canonical", "permutation"}:
        raise ValueError(f"bad ordering {ordering!r}")
    if cache_mode is not None and cache_mode not in CACHE_MODES:
        raise ValueError(f"bad cache_mode {cache_mode!r}; expected one of {CACHE_MODES}")
    adapter = get_adapter(algorithm)
    snapshot = snapshot_from_fixture(fixture)
    truth = _truth_for(fixture)
    store: MutableMapping[str, str] = cache if cache is not None else {}
    hits = [0]
    evaluate = _make_evaluator(fixture, truth, store, read_cache=cache_mode != "cold", hits=hits)
    optimization: dict[str, Any] = {
        "mode": "budgeted", "ordering": ordering, "max_evaluations": budget,
        "seed": seed, "workers": 1,
    }
    if solver is not None:
        optimization["solver"] = {"enabled": bool(solver)}
    config = RunConfig.model_validate({
        "verification": {"backend": "local", "test": ["pytest -q"]},
        "optimization": optimization,
    })
    context = AdapterContext(
        case_id=str(fixture["case"]), fixture=fixture, snapshot=snapshot,
        ids=snapshot.canonical_ids, config=config, evaluate=evaluate, relations=Relations(),
        budget=budget, seed=seed, ordering=ordering, cache_mode=cache_mode,
    )
    result = adapter.run(context)
    context.cache_hits = hits[0]
    return _adapter_row(adapter, context, result, truth)

run_adapter = run_case = run_algorithm

__all__ = [
    "ADAPTERS", "ALGORITHMS", "CACHE_MODES", "OPT_IN_ADAPTERS", "REGISTRY",
    "AdapterContext", "AlgorithmAdapter", "adapter_names", "execute_adapter",
    "get_adapter", "opt_in_adapter_names", "run_adapter", "run_algorithm", "run_case",
    "snapshot_from_fixture",
]
