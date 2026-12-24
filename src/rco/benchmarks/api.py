from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from rco.benchmarks import fixtures as fx
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot
from rco.optimization import Relations, adaptive_search, exhaustive_search, greedy_prefix_search

ROOT = Path(__file__).resolve().parents[3]
ALGORITHMS = ("fifo", "exhaustive", "adaptive")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    _require(manifest.get("schema_version") == 1, "unsupported manifest schema_version")
    _require(manifest.get("mode") == "offline", "manifest mode must be offline")
    policy = manifest.get("policy") or {}
    _require(isinstance(policy, dict), "manifest policy must be an object")
    _require(policy.get("network", False) is False, "offline manifest forbids network access")
    ordering = policy.get("ordering", "canonical")
    _require(ordering in {"canonical", "permutation"}, f"bad ordering {ordering!r}")
    budget, seed = manifest.get("budget"), manifest.get("seed")
    _require(isinstance(budget, int) and budget > 0, "budget must be a positive integer")
    _require(isinstance(seed, int), "manifest seed must be an integer")
    algorithms, cases = manifest.get("algorithms"), manifest.get("cases")
    _require(isinstance(algorithms, list) and bool(algorithms)
             and set(algorithms) <= set(ALGORITHMS), "unknown algorithms")
    _require(isinstance(cases, list) and bool(cases), "manifest cases must be a non-empty list")
    _require(len(cases) == len(set(cases)), "manifest cases must be unique")
    for case_id in cases:
        _require(case_id in fx.FIXTURES_BY_ID, f"unknown fixture case {case_id!r}")
    reference = manifest.get("fixture_catalogue")
    _require(isinstance(reference, dict), "manifest must reference fixture_catalogue")
    for key in ("path", "checksum", "license", "revision"):
        _require(bool(reference.get(key)), f"fixture_catalogue missing {key}")
    catalogue_path = Path(str(reference["path"]))
    if not catalogue_path.is_file():
        catalogue_path = ROOT / catalogue_path
    _require(catalogue_path.is_file(), f"fixture catalogue not found: {catalogue_path}")
    checksum = "sha256:" + hashlib.sha256(catalogue_path.read_bytes()).hexdigest()
    _require(checksum == reference["checksum"], "fixture catalogue checksum mismatch")
    catalogue = json.loads(catalogue_path.read_text(encoding="utf-8"))
    _require(catalogue.get("license") == reference["license"] == fx.LICENSE, "licence mismatch")
    _require(catalogue.get("revision") == reference["revision"] == fx.REVISION, "revision mismatch")
    entries = {entry.get("case"): entry for entry in catalogue.get("fixtures", [])}
    for case_id in cases:
        entry = entries.get(case_id)
        _require(entry is not None, f"case {case_id!r} missing from fixture catalogue")
        _require(entry.get("checksum") == fx.fixture_digest(fx.FIXTURES_BY_ID[case_id]),
                 f"fixture checksum mismatch for {case_id}")
        _require(entry.get("license") == fx.LICENSE and entry.get("revision") == fx.REVISION,
                 f"fixture licence or revision mismatch for {case_id}")
    return {"cases": list(cases), "algorithms": list(algorithms),
            "budget": budget, "seed": seed, "ordering": ordering}


def _run_case(fixture: fx.Fixture, algorithm: str, *, budget: int, seed: int, ordering: str,
              cache: dict[str, str], misses: dict[str, str]) -> dict[str, Any]:
    prs = tuple(PullRequest(
        id=p, ref=f"refs/heads/pr/{p}", sha=f"{i:040x}", changed_files=(f"{p}.txt",),
        changed_lines=1) for i, p in enumerate(fixture.prs, start=1))
    snapshot = Snapshot(
        repo_path="/synthetic", repo_identity=f"synthetic:{fixture.id}", base_ref="main",
        base_sha="0" * 40, prs=prs, total_open_prs=len(prs), git_version="synthetic")
    config = RunConfig.model_validate({
        "verification": {"backend": "local", "test": ["pytest -q"]},
        "optimization": {"mode": "budgeted", "ordering": ordering, "max_evaluations": budget,
                         "seed": seed, "workers": 1, "solver": {"enabled": False}}})
    passing, unknown = set(fixture.passing), dict(fixture.unknown)

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        key = f"{fixture.id}:{'|'.join(order)}"
        if key in cache:
            return Evaluation(Candidate(order), Outcome(cache[key]), 0, from_cache=True)
        outcome = unknown.get(order, "PASS" if order in passing else fixture.default)
        misses[key] = outcome
        return Evaluation(Candidate(order), Outcome(outcome), 0)

    ids, relations = snapshot.canonical_ids, Relations()
    if algorithm == "fifo":
        result = greedy_prefix_search(ids, snapshot=snapshot, order=ids, config=config,
                                      evaluate=evaluate, relations=relations)
    elif algorithm == "exhaustive":
        result = exhaustive_search(ids, snapshot=snapshot, config=config, evaluate=evaluate,
                                   relations=relations)
    else:
        result = adaptive_search(ids, snapshot=snapshot, config=config, evaluate=evaluate,
                                 relations=relations)
    oracle = fx.oracle_optimum(fixture)
    gap = None if oracle in (None, 0) else round(100.0 * (oracle - result.lower_bound) / oracle, 4)
    return {"case": fixture.id, "algorithm": algorithm, "status": result.status.value,
            "verification_outcome": fixture.verification_outcome,
            "selected_ids": list(result.selected), "lower_bound": result.lower_bound,
            "upper_bound": result.upper_bound, "oracle_optimum": oracle,
            "oracle_gap_percent": gap, "evaluations": result.evaluations,
            "cache_hits": result.cache_hits, "cache_mode": "warm" if result.cache_hits else "cold"}


def run_manifest(manifest: dict[str, Any], *, output_dir: Path) -> dict[str, Any]:
    validated = validate_manifest(manifest)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    cache_path = output / "benchmark-cache.json"
    loaded = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    cache, misses, rows = dict(loaded), {}, []
    for case_id in validated["cases"]:
        fixture = fx.FIXTURES_BY_ID[case_id]
        for algorithm in validated["algorithms"]:
            rows.append(_run_case(
                fixture, algorithm, budget=validated["budget"], seed=validated["seed"],
                ordering=validated["ordering"], cache=cache, misses=misses))
    cache.update(misses)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
    report = {"schema_version": 1, "manifest": manifest.get("name", ""), "mode": "offline",
              "suite": manifest.get("suite", "smoke"), "budget": validated["budget"],
              "seed": validated["seed"], "cache_mode": "warm" if loaded else "cold",
              "cache_hits": sum(row["cache_hits"] for row in rows), "rows": rows}
    (output / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return report


def score_frozen(witness_path: Path, truth: dict[str, Any]) -> dict[str, Any]:
    witness = json.loads(Path(witness_path).read_text(encoding="utf-8"))
    passing = {tuple(str(item) for item in order) for order in truth.get("passing", [])}
    oracle = max((len(order) for order in passing), default=0)
    declared = truth.get("oracle_optimum")
    if declared is not None and int(declared) != oracle:
        raise ValueError(f"truth declares {declared} but passing orders give {oracle}")
    selected = tuple(str(item) for item in witness.get("selected_ids", []))
    lower = int(witness.get("lower_bound", len(selected)))
    upper = int(witness.get("upper_bound", len(selected)))
    if selected and selected not in passing:
        raise ValueError("frozen witness selects an order absent from the truth table")
    if not 0 <= lower <= oracle <= upper:
        raise ValueError(f"bounds {lower}..{upper} exclude oracle optimum {oracle}")
    if str(witness.get("status", "")) == "OPTIMAL" and not (
            lower == upper == oracle and len(selected) == oracle):
        raise ValueError("false optimality: OPTIMAL witness does not meet the oracle optimum")
    gap = None if oracle == 0 else round(100.0 * (oracle - lower) / oracle, 4)
    return {"valid": True, "oracle_optimum": oracle, "selected_size": len(selected),
            "lower_bound": lower, "upper_bound": upper, "oracle_gap_percent": gap}
