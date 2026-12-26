from __future__ import annotations

import csv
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
REPORT_COLUMNS = (
    "case", "algorithm", "status", "verification_outcome", "selected_ids", "lower_bound",
    "upper_bound", "oracle_optimum", "oracle_gap_percent", "evaluations", "cache_hits",
    "cache_mode",
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _fixtures_for_seed(seed: int) -> dict[str, dict[str, Any]]:
    return fx.generate_fixtures(seed)


def catalog_entries(seed: int = fx.SMOKE_SEED) -> list[dict[str, str]]:
    fixtures = _fixtures_for_seed(seed)
    entries = []
    for case_id in fx.REQUIRED_CASES:
        fixture = fixtures[case_id]
        entries.append({
            "case": case_id,
            "checksum": "sha256:" + fx.fixture_checksum(fixture),
            "license": fx.LICENCE,
            "revision": fx.PINNED_REVISION,
        })
    return entries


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
    fixtures = _fixtures_for_seed(seed)
    for case_id in cases:
        _require(case_id in fixtures and case_id in fx.REQUIRED_CASES,
                 f"unknown fixture case {case_id!r}")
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
    _require(catalogue.get("license") == reference["license"] == fx.LICENCE, "licence mismatch")
    _require(catalogue.get("revision") == reference["revision"] == fx.PINNED_REVISION,
             "revision mismatch")
    entries = {entry.get("case"): entry for entry in catalogue.get("fixtures", [])}
    for case_id in cases:
        entry = entries.get(case_id)
        _require(entry is not None, f"case {case_id!r} missing from fixture catalogue")
        expected = "sha256:" + fx.fixture_checksum(fixtures[case_id])
        _require(entry.get("checksum") == expected,
                 f"fixture checksum mismatch for {case_id}")
        _require(entry.get("license") == fx.LICENCE
                 and entry.get("revision") == fx.PINNED_REVISION,
                 f"fixture licence or revision mismatch for {case_id}")
    return {"cases": list(cases), "algorithms": list(algorithms),
            "budget": budget, "seed": seed, "ordering": ordering}


def _row_outcome(fixture: dict[str, Any], truth: fx.GroundTruth) -> str:
    if not fixture["base"].get("passes", True):
        return "UNSUPPORTED"
    return truth.inconclusive_outcome or "PASS"


def _run_case(fixture: dict[str, Any], algorithm: str, *, budget: int, seed: int,
              ordering: str, cache: dict[str, str], misses: dict[str, str]) -> dict[str, Any]:
    case_id = fixture["case"]
    prs = tuple(PullRequest(
        id=candidate["id"], ref=candidate.get("ref", f"refs/heads/pr/{candidate['id']}"),
        sha=candidate.get("sha", "0" * 40),
        changed_files=tuple(sorted(candidate.get("files", {"file.txt": ""}).keys())),
        changed_lines=1) for candidate in fixture["candidates"])
    snapshot = Snapshot(
        repo_path="/synthetic", repo_identity=f"synthetic:{case_id}", base_ref="main",
        base_sha=fixture["base"]["sha"], prs=prs, total_open_prs=len(prs),
        git_version="synthetic")
    config = RunConfig.model_validate({
        "verification": {"backend": "local", "test": ["pytest -q"]},
        "optimization": {"mode": "budgeted", "ordering": ordering, "max_evaluations": budget,
                         "seed": seed, "workers": 1, "solver": {"enabled": False}}})
    truth = fx.ground_truths()[case_id]
    passing = set(truth.passing_orders)
    inconclusive = {order: truth.inconclusive_outcome or "UNRESOLVED"
                    for order in truth.inconclusive_orders}

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        key = f"{case_id}:{'|'.join(order)}"
        if key in cache:
            return Evaluation(Candidate(order), Outcome(cache[key]), 0, from_cache=True)
        outcome = inconclusive.get(order, "PASS" if order in passing else "TEST_FAILURE")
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
    oracle = truth.oracle_optimum
    gap = None if oracle in (None, 0) else round(100.0 * (oracle - result.lower_bound) / oracle, 4)
    return {"case": case_id, "algorithm": algorithm, "status": result.status.value,
            "verification_outcome": _row_outcome(fixture, truth),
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
    fixtures = _fixtures_for_seed(validated["seed"])
    cache, misses, rows = dict(loaded), {}, []
    for case_id in validated["cases"]:
        fixture = fixtures[case_id]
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
    _write_report_csv(output / "report.csv", report)
    _write_report_markdown(output / "report.md", report)
    return report


def _cell(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    return "null" if value is None else str(value)


def _write_report_csv(path: Path, report: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_COLUMNS)
        writer.writeheader()
        for row in report["rows"]:
            writer.writerow({column: _cell(row.get(column)) for column in REPORT_COLUMNS})


def _write_report_markdown(path: Path, report: dict[str, Any]) -> None:
    lines = [
        "# Benchmark report",
        "",
        f"- suite: {report['suite']}",
        f"- mode: {report['mode']}",
        f"- budget: {report['budget']}",
        f"- seed: {report['seed']}",
        f"- cache: {report['cache_mode']} ({report['cache_hits']} hits)",
        "",
        "| " + " | ".join(REPORT_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in REPORT_COLUMNS) + " |",
    ]
    for row in report["rows"]:
        cells = [_cell(row.get(column)).replace("|", "\\|") for column in REPORT_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
