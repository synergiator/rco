"""Stable benchmark adapter interface and the five mandatory baseline algorithms.
Adapters share snapshot, evaluation semantics, relations, seed, ordering and budget accounting.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from rco.benchmarks import fixtures as fx
from rco.config import OrderingPolicy, RunConfig
from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot, Status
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
    # Match the production dispatch: prefix_pruning swaps in the streaming sweep that cuts
    # identical ordered starts after a certified conflict or failed intermediate gate.
    from rco.search.prefix import prefix_search

    exact = prefix_search if context.config.optimization.prefix_pruning else exhaustive_search
    return exact(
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

BULKPR_REQUIREMENT_FIELDS: tuple[str, ...] = (
    "policy", "verification", "verification_policy", "protocol",
    "ordering", "ordering_mode", "order_mode", "order_requirement",
    "rolling", "rolling_verification", "incremental", "requirements",
    "manifest_requirements", "required_order", "order", "merge_order",
    "candidate_order", "ordered_ids", "sequence",
)
_BULKPR_POLICY_ALIASES = {
    "incremental": "incremental", "prefix": "incremental", "final": "final",
    "rolling": "rolling", "rolling-incremental": "rolling",
}
_BULKPR_CANONICAL_ORDER_MODES = frozenset({"canonical", "fixture", "manifest", "input",
                                           "upstream"})
_BULKPR_FIXED_ORDER_MODES = frozenset({"fixed", "exact", "required", "strict", "declared"})
_BULKPR_ORDER_FIELDS = (
    "required_order", "order", "merge_order", "candidate_order", "ordered_ids", "sequence",
)

def _bulkpr_norm(value: Any) -> str:
    return str(value).strip().lower().replace("_", "-")

def _bulkpr_incompat(requirement: str, declared: Any, reason: str) -> dict[str, Any]:
    return {"requirement": requirement, "declared": declared, "reason": reason}

def _bulkpr_flag(value: Any) -> bool:
    if isinstance(value, str):
        return _bulkpr_norm(value) in {"1", "true", "yes", "on", "required", "rolling"}
    return bool(value)

def _bulkpr_sources(fixture: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    sources: list[Mapping[str, Any]] = [fixture]
    for key in ("requirements", "manifest_requirements", "manifest"):
        if isinstance(fixture.get(key), Mapping):
            sources.append(fixture[key])
    for source in list(sources):
        for key in ("verification", "policy", "requirements"):
            if isinstance(source.get(key), Mapping):
                sources.append(source[key])
    return sources

def _bulkpr_parse_order(value: Any) -> tuple[tuple[str, ...] | None, bool]:
    if isinstance(value, str) and not value.strip().startswith("["):
        return tuple(part.strip() for part in value.split(",") if part.strip()), True
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None, False
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return tuple(value), True
    return None, False

def _bulkpr_plan(
    fixture: Mapping[str, Any], snapshot: Snapshot, ids: tuple[str, ...], ordering: str,
) -> tuple[dict[str, Any], tuple[str, ...] | None, list[dict[str, Any]]]:
    policy: str | None = None
    rolling = False
    order_mode: str | None = None
    raw_orders: list[tuple[str, Any]] = []
    for source in _bulkpr_sources(fixture):
        for key in ("policy", "verification_policy", "protocol"):
            value = source.get(key)
            if isinstance(value, Mapping):
                value = value.get("policy", value.get("protocol", value.get("mode")))
            if isinstance(value, str):
                normalized = _bulkpr_norm(value)
                found = _BULKPR_POLICY_ALIASES.get(normalized, normalized)
                if found and policy is None:
                    policy = found
        value = source.get("verification")
        if isinstance(value, str):
            found = _BULKPR_POLICY_ALIASES.get(_bulkpr_norm(value), "")
            if found and policy is None:
                policy = found
        if any(_bulkpr_flag(source.get(key)) for key in ("rolling", "rolling_verification")):
            rolling = True
        if _bulkpr_flag(source.get("incremental")) and policy is None:
            policy = "incremental"
        for key in ("ordering", "ordering_mode", "order_mode", "order_requirement"):
            value = source.get(key)
            if isinstance(value, str):
                normalized = _bulkpr_norm(value)
                alias = _BULKPR_POLICY_ALIASES.get(normalized)
                if alias:
                    if policy is None:
                        policy = alias
                elif normalized and order_mode is None:
                    order_mode = normalized
            elif isinstance(value, (list, tuple)):
                raw_orders.append((key, value))
        for key in _BULKPR_ORDER_FIELDS:
            if source.get(key) is not None:
                raw_orders.append((key, source[key]))

    honored: list[dict[str, Any]] = []
    incompatibilities: list[dict[str, Any]] = []
    if rolling or policy == "rolling":
        incompatibilities.append(_bulkpr_incompat(
            "rolling_verification", True,
            "rolling verification is not supported by the BulkPR adapter; "
            "the behaviour is recorded as incompatible, not approximated"))
    if policy is not None and policy != "rolling":
        if policy in {"incremental", "final"}:
            honored.append({"requirement": "verification_policy", "declared": policy})
        else:
            incompatibilities.append(_bulkpr_incompat(
                "verification_policy", policy, f"unsupported verification policy {policy!r}"))

    explicit_order: tuple[str, ...] | None = None
    for source, raw in raw_orders:
        parsed, valid = _bulkpr_parse_order(raw)
        if not valid:
            incompatibilities.append(_bulkpr_incompat(
                "order", raw, f"invalid required order declared in {source}"))
            explicit_order = None
            break
        if parsed is None:
            continue
        if explicit_order is None:
            explicit_order = parsed
        elif parsed != explicit_order:
            incompatibilities.append(_bulkpr_incompat(
                "order", list(parsed),
                "conflicting required orders declared in fixture/manifest"))
            explicit_order = None
            break

    canonical_ids = snapshot.canonical(ids)
    if order_mode is not None:
        if order_mode in _BULKPR_CANONICAL_ORDER_MODES:
            if explicit_order is not None and explicit_order != canonical_ids:
                incompatibilities.append(_bulkpr_incompat(
                    "ordering", order_mode,
                    "declared fixed order conflicts with canonical ordering"))
                explicit_order = None
            else:
                honored.append({"requirement": "ordering", "declared": order_mode})
        elif order_mode == "permutation":
            if ordering != "permutation":
                incompatibilities.append(_bulkpr_incompat(
                    "ordering", order_mode,
                    "permutation ordering is incompatible with the canonical run"))
            elif explicit_order is not None:
                incompatibilities.append(_bulkpr_incompat(
                    "ordering", order_mode,
                    "permutation ordering conflicts with a fixed required order"))
                explicit_order = None
            else:
                honored.append({"requirement": "ordering", "declared": order_mode})
        elif order_mode in _BULKPR_FIXED_ORDER_MODES:
            if explicit_order is None:
                incompatibilities.append(_bulkpr_incompat(
                    "ordering", order_mode,
                    "fixed ordering requirement declares no explicit order"))
            else:
                honored.append({"requirement": "ordering", "declared": order_mode})
        else:
            incompatibilities.append(_bulkpr_incompat(
                "ordering", order_mode, f"unsupported ordering requirement {order_mode!r}"))

    if explicit_order is not None:
        duplicates = sorted({item for item in explicit_order if explicit_order.count(item) > 1})
        unknown = [item for item in explicit_order if item not in ids]
        missing = [item for item in canonical_ids if item not in explicit_order]
        problem = (("required order repeats candidate ids", duplicates) if duplicates else
                   ("required order contains unknown candidate ids", unknown) if unknown else
                   ("required order omits candidate ids", missing) if missing else None)
        if problem is not None:
            incompatibilities.append(_bulkpr_incompat(
                "order", list(explicit_order), f"{problem[0]}: {problem[1]!r}"))
            explicit_order = None
        else:
            honored.append({"requirement": "order", "declared": list(explicit_order)})

    requirements = {
        "policy": policy, "rolling": rolling or policy == "rolling",
        "ordering": order_mode,
        "required_order": list(explicit_order) if explicit_order is not None else None,
        "honored": honored, "incompatibilities": incompatibilities,
        "compatible": not incompatibilities,
    }
    return requirements, explicit_order, incompatibilities

def _bulkpr_declares_requirements(fixture: Mapping[str, Any]) -> bool:
    return any(key in fixture for key in BULKPR_REQUIREMENT_FIELDS)

def _bulkpr_notes(items: list[dict[str, Any]], kind: str) -> list[str]:
    if kind == "honoured":
        return [f"honoured BulkPR requirement {item['requirement']}={item.get('declared')!r}"
                for item in items]
    return [f"incompatible BulkPR requirement {item['requirement']}="
            f"{item.get('declared')!r}: {item['reason']}" for item in items]

def _bulkpr_ordered_fixture(
    fixture: Mapping[str, Any], explicit_order: tuple[str, ...],
) -> dict[str, Any]:
    raw = fixture.get("candidates")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return dict(fixture)
    rank = {pr_id: index for index, pr_id in enumerate(explicit_order)}
    candidates = sorted((dict(item) for item in raw),
                        key=lambda item: rank.get(str(item.get("id")), len(rank)))
    return {**fixture, "candidates": candidates}

def _bulkpr_canonical_config(config: RunConfig) -> RunConfig:
    if config.optimization.ordering is OrderingPolicy.CANONICAL:
        return config
    updated = config.optimization.model_copy(update={"ordering": OrderingPolicy.CANONICAL})
    return config.model_copy(update={"optimization": updated})

def _run_bulkpr(context: AdapterContext) -> SearchResult:
    requirements, explicit_order, incompatibilities = _bulkpr_plan(
        context.fixture, context.snapshot, context.ids, context.ordering)
    context.details["bulkpr_requirements"] = requirements
    if incompatibilities:
        context.details["bulkpr_incompatibilities"] = incompatibilities
        context.details["notes"] = _bulkpr_notes(incompatibilities, "incompatible")
        return SearchResult(
            status=Status.UNKNOWN, lower_bound=0, upper_bound=len(context.ids),
            stop_reason="incompatible_requirements",
            reason="; ".join(context.details["notes"]))
    if explicit_order is not None and context.snapshot.canonical(context.ids) != explicit_order:
        rank = {pr_id: index for index, pr_id in enumerate(explicit_order)}
        ordered_prs = tuple(sorted(context.snapshot.prs,
                                   key=lambda pr: rank.get(pr.id, len(rank))))
        context = replace(
            context, snapshot=replace(context.snapshot, prs=ordered_prs),
            ids=explicit_order, config=_bulkpr_canonical_config(context.config))
    if requirements["honored"]:
        context.details["notes"] = _bulkpr_notes(requirements["honored"], "honoured")
    return _greedy_prefix(context, context.ids)

OPT_IN_ADAPTERS: dict[str, AlgorithmAdapter] = {
    "bulkpr": _CallableAdapter("bulkpr", _run_bulkpr),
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
    requirements = context.details.get("bulkpr_requirements")
    if requirements is not None:
        row["bulkpr_requirements"] = requirements
        row["requirements_compatible"] = not bool(requirements.get("incompatibilities"))
    incompatibilities = context.details.get("bulkpr_incompatibilities")
    if incompatibilities:
        row["incompatibilities"] = list(incompatibilities)
        row["requirements_compatible"] = False
        row["verification_outcome"] = "UNSUPPORTED"
        row["incompatible"] = True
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
    algorithm: str, fixture: Mapping[str, Any], *, budget: int | None = None,
    seed: int = fx.SMOKE_SEED,
    ordering: str = "canonical", cache: MutableMapping[str, str] | None = None,
    cache_mode: str | None = None, solver: bool | None = None,
) -> dict[str, Any]:
    """Run one baseline algorithm against one fixture at the manifest budget.

    ``solver`` is explicit on every row and defaults to the configuration's on state; callers
    can opt out with ``solver=False``. ``cache_mode`` is ``"cold"``, ``"warm"`` or ``None``.
    """
    if algorithm.strip().lower() in SECONDARY_DATASETS:
        return execute_case(fixture, adapter=algorithm)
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
    requirement_plan = None
    if _bulkpr_declares_requirements(fixture):
        requirement_plan = _bulkpr_plan(fixture, snapshot, snapshot.canonical_ids, ordering)
    if requirement_plan is not None:
        requirements, explicit_order, incompatibilities = requirement_plan
        if incompatibilities:
            context = AdapterContext(
                case_id=str(fixture["case"]), fixture=fixture, snapshot=snapshot,
                ids=snapshot.canonical_ids, config=config, evaluate=evaluate,
                relations=Relations(), budget=budget, seed=seed, ordering=ordering,
                cache_mode=cache_mode, details={
                    "bulkpr_requirements": requirements,
                    "bulkpr_incompatibilities": incompatibilities,
                    "notes": _bulkpr_notes(incompatibilities, "incompatible"),
                })
            context.cache_hits = hits[0]
            result = SearchResult(
                status=Status.UNKNOWN, lower_bound=0, upper_bound=len(context.ids),
                stop_reason="incompatible_requirements",
                reason="; ".join(context.details["notes"]))
            return _adapter_row(adapter, context, result, truth)
        if explicit_order is not None:
            fixture = _bulkpr_ordered_fixture(fixture, explicit_order)
            snapshot = snapshot_from_fixture(fixture)
            config = _bulkpr_canonical_config(config)
    context = AdapterContext(
        case_id=str(fixture["case"]), fixture=fixture, snapshot=snapshot,
        ids=snapshot.canonical_ids, config=config, evaluate=evaluate, relations=Relations(),
        budget=budget, seed=seed, ordering=ordering, cache_mode=cache_mode,
    )
    if requirement_plan is not None:
        requirements = requirement_plan[0]
        context.details["bulkpr_requirements"] = requirements
        if requirements["honored"]:
            context.details["notes"] = _bulkpr_notes(requirements["honored"], "honoured")
    result = adapter.run(context)
    context.cache_hits = hits[0]
    return _adapter_row(adapter, context, result, truth)
NORMALIZED_SCHEMA_ID = "normalized-test-v1"
SECONDARY_DATASETS: tuple[str, ...] = ("mcon4j", "ast-merging")
PROVENANCE_FIELDS: tuple[str, ...] = ("sha256", "license", "source")
_DATASET_ALIASES = {"mcon4j": "mcon4j", "mcon-4j": "mcon4j", "mcon": "mcon4j",
                    "astmerging": "ast-merging", "ast-merging": "ast-merging",
                    "astmergingevaluation": "ast-merging"}
_GIT_ENV = {
    **dict.fromkeys(("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"), "RCO"),
    **dict.fromkeys(("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"), "rco@localhost.invalid"),
    **dict.fromkeys(("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"), "2000-01-01T00:00:00+0000"),
    "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
}

def _canonical_dataset(name: str) -> str:
    key = str(name).strip().lower().replace("_", "-").replace(" ", "-")
    if key not in _DATASET_ALIASES:
        raise ValueError(f"unknown secondary dataset adapter {name!r}")
    return _DATASET_ALIASES[key]

def validate_provenance(payload: Any) -> dict[str, str]:
    """Require explicit sha256, license and source; absent or null fields are errors."""
    prov = payload.get("provenance") if isinstance(payload, Mapping) else None
    if not isinstance(prov, Mapping):
        raise ValueError("fixture is missing provenance")
    clean = {key: prov.get(key) for key in PROVENANCE_FIELDS}
    for key, value in clean.items():
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"fixture provenance missing {key}")
    return {key: value.strip() for key, value in clean.items()}

def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        return [value]
    return list(value) if isinstance(value, Sequence) else [value]

def _plan(fixture: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    raw = fixture.get("candidates", fixture.get("prs", []))
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("fixture candidates must be a list of objects")
    candidates = [{"id": str(i), **item} for i, item in enumerate(raw)]
    ids = [c["id"] for c in candidates]
    order = fixture.get("candidate_order")
    order = ids if order is None else [order] if isinstance(order, str) else order
    if not isinstance(order, Sequence) or isinstance(order, (str, bytes)):
        raise ValueError(f"invalid candidate_order {order!r}")
    order = [str(x) for x in order]
    if any(x not in ids for x in order):
        raise ValueError(f"unknown candidate_order ids: {order}")
    return candidates, order

def _gate_commands(fixture: Mapping[str, Any]) -> list[str | list[str]]:
    raw = fixture.get("gates", fixture.get("verification", fixture.get("verification_commands")))
    if isinstance(raw, Mapping):
        raw = [v for k in ("setup", "build", "test") for v in _as_list(raw.get(k))]
    commands: list[str | list[str]] = []
    for entry in _as_list(raw):
        value = entry.get("command") if isinstance(entry, Mapping) else entry
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            value = [str(part) for part in value]
        if (isinstance(value, str) and value.strip()) or (isinstance(value, list) and value):
            commands.append(value)
        elif value is not None:
            raise ValueError(f"invalid gate entry {entry!r}")
    return commands

def _git(repo: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **_GIT_ENV}
    argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "credential.helper=", *args]
    done = subprocess.run(argv, cwd=repo, capture_output=True, text=True, env=env,
                          check=False, timeout=120)
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done

def _write_files(root: Path, files: Any) -> None:
    for relative, content in (files.items() if isinstance(files, Mapping) else ()):
        path = Path(str(relative))
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"fixture path escapes repository: {relative!r}")
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")

def _build_repo(repo: Path, fixture: Mapping[str, Any],
                candidates: list[dict[str, Any]]) -> dict[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main", check=True)
    _write_files(repo, (fixture.get("base") or {}).get("files", {}))
    _git(repo, "add", "-A", check=True)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base", check=True)
    specs: dict[str, str] = {}
    for index, candidate in enumerate(candidates):
        branch = f"rco-candidate-{index}"
        _git(repo, "checkout", "-q", "-B", branch, "main", check=True)
        _write_files(repo, candidate.get("files", {}))
        _git(repo, "add", "-A", check=True)
        _git(repo, "commit", "-q", "--allow-empty", "-m",
             f"candidate {candidate['id']}", check=True)
        specs[str(candidate["id"])] = branch
    _git(repo, "checkout", "-q", "main", check=True)
    return specs

def _execute_fixture(fixture: Mapping[str, Any]) -> dict[str, Any]:
    candidates, order = _plan(fixture)
    commands = _gate_commands(fixture)
    conflict_files: list[str] = []
    gates: list[dict[str, Any]] = []
    detail = ""
    with tempfile.TemporaryDirectory(prefix="rco-normalized-fixture-") as tmp:
        repo = Path(tmp) / "repo"
        specs = _build_repo(repo, fixture, candidates)
        for step, candidate_id in enumerate(order):
            done = _git(repo, "merge", "--no-ff", "--no-edit", "-m",
                        f"merge {step} {candidate_id}", specs[candidate_id])
            if done.returncode == 0:
                continue
            diffs = _git(repo, "diff", "--name-only", "--diff-filter=U")
            conflict_files = [x for x in diffs.stdout.splitlines() if x.strip()]
            detail = (done.stderr or done.stdout).strip()
            classification = "MERGE_CONFLICT" if conflict_files else "INFRASTRUCTURE_FAILURE"
            break
        else:
            classification = "UNSUPPORTED" if not commands else "PASS"
            for command in commands:
                shell = isinstance(command, str)
                try:
                    done = subprocess.run(command, cwd=repo, shell=shell, capture_output=True,
                                          text=True, timeout=120, check=False)
                    passed = done.returncode == 0
                    gates.append({"command": command, "returncode": done.returncode,
                                  "passed": passed, "output": (done.stdout + done.stderr)[-1000:]})
                    if not passed:
                        classification = "TEST_FAILURE"
                except subprocess.TimeoutExpired:
                    classification = "TIMEOUT"
                except OSError as exc:
                    classification, detail = "INFRASTRUCTURE_FAILURE", str(exc)
                if classification != "PASS":
                    break
    derived = bool(fixture.get("derived", False))
    return {
        "case": str(fixture.get("case", fixture.get("id", ""))),
        "candidate_order": list(order), "selected_ids": list(order),
        "classification": classification, "outcome": classification,
        "verification_outcome": classification, "derived": derived,
        "case_origin": "derived" if derived else "original",
        "verification_coverage": "gates" if gates else None,
        "conflict_files": conflict_files, "gate_results": gates, "detail": detail,
    }

def validate_fixture(fixture: Any) -> dict[str, Any]:
    """Validate provenance and normalized fixture shape before any execution."""
    if not isinstance(fixture, Mapping):
        raise ValueError("fixture must be an object")
    validate_provenance(fixture)
    _plan(fixture)
    return dict(fixture)

def execute_case(fixture: Mapping[str, Any], *, adapter: str | None = None) -> dict[str, Any]:
    """Execute one normalized-test-v1 case against a real temporary Git repository."""
    validated = validate_fixture(fixture)
    provenance = validate_provenance(validated)
    dataset = adapter if adapter is not None else validated.get("dataset")
    name = _canonical_dataset(str(dataset)) if dataset else ""
    row = _execute_fixture(validated)
    row.update({"dataset": name, "adapter": name, "provenance": provenance})
    if "expected_outcome" in validated:
        row["upstream_expected_outcome"] = validated["expected_outcome"]
        row["expected_outcome_matches"] = validated["expected_outcome"] == row["outcome"]
    return row

classify_case = execute_case

DATASET_ADAPTERS: dict[str, Callable[..., dict[str, Any]]] = {
    name: (lambda fixture, _name=name: execute_case(fixture, adapter=_name))
    for name in SECONDARY_DATASETS}

def get_dataset_adapter(name: str) -> Callable[..., dict[str, Any]]:
    return DATASET_ADAPTERS[_canonical_dataset(name)]

def run_secondary_case(name: str, fixture: Mapping[str, Any]) -> dict[str, Any]:
    return get_dataset_adapter(name)(fixture)

def load_json_fixture(path: str | Path) -> Any:
    """Load JSON fixture data; malformed JSON raises ``ValueError``."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"malformed JSON in {path}: {exc}") from exc

def execute_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Run a normalized manifest/list of cases and emit a provenance-bearing report."""
    if not isinstance(manifest, Mapping):
        raise ValueError("manifest must be an object")
    raw = manifest.get("cases", manifest.get("fixtures"))
    if isinstance(raw, Mapping):
        raw = list(raw.values())
    if not isinstance(raw, list) or not raw:
        raise ValueError("manifest must declare a non-empty cases list")
    provenance = validate_provenance(manifest) if "provenance" in manifest else None
    adapter = manifest.get("dataset") or manifest.get("adapter")
    rows = [execute_case(case, adapter=adapter) for case in raw]
    return {"schema_version": 1, "results": rows,
            "provenance": provenance or rows[0]["provenance"]}

run_adapter = run_case = run_algorithm

__all__ = [
    "ADAPTERS", "ALGORITHMS", "BULKPR_REQUIREMENT_FIELDS", "CACHE_MODES", "DATASET_ADAPTERS",
    "NORMALIZED_SCHEMA_ID",
    "OPT_IN_ADAPTERS", "PROVENANCE_FIELDS", "REGISTRY", "SECONDARY_DATASETS", "AdapterContext",
    "AlgorithmAdapter", "adapter_names", "classify_case", "execute_adapter", "execute_case",
    "execute_manifest", "get_adapter", "get_dataset_adapter", "load_json_fixture",
    "opt_in_adapter_names", "run_adapter", "run_algorithm", "run_case", "run_secondary_case",
    "snapshot_from_fixture", "validate_fixture", "validate_provenance",
]
