from __future__ import annotations

import csv
import hashlib
import json
import platform
import time
from importlib import metadata
from pathlib import Path
from typing import Any

from rco.benchmarks import adapters as benchmark_adapters
from rco.benchmarks import fixtures as fx

ROOT = Path(__file__).resolve().parents[3]
REPORT_SCHEMA_VERSION = 1
ALGORITHMS = benchmark_adapters.ALGORITHMS
SUPPORTED_ALGORITHMS = frozenset((*ALGORITHMS, "exhaustive"))
execute_case = classify_case = benchmark_adapters.execute_case
validate_provenance = benchmark_adapters.validate_provenance
REPORT_COLUMNS = (
    "case", "algorithm", "status", "verification_outcome", "verification_coverage",
    "selected_ids", "lower_bound", "upper_bound", "oracle_optimum", "oracle_gap_percent",
    "evaluations", "budget", "cache_hits", "cache_mode", "tree_sha", "cpu_seconds",
    "elapsed_seconds", "derived",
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
    _require(isinstance(manifest, dict), "manifest must be an object")
    version = manifest.get("schema_version")
    _require(isinstance(version, int) and not isinstance(version, bool) and version == 1,
             "unsupported manifest schema_version")
    _require(manifest.get("mode") == "offline", "manifest mode must be offline")
    policy = manifest.get("policy")
    _require(isinstance(policy, dict), "manifest policy must be an object")
    _require(policy.get("network") is False, "offline manifest forbids network access")
    ordering = policy.get("ordering")
    _require(ordering in {"canonical", "permutation"}, f"bad ordering {ordering!r}")
    budget, seed = manifest.get("budget"), manifest.get("seed")
    _require(isinstance(budget, int) and not isinstance(budget, bool) and budget > 0,
             "budget must be a positive integer")
    _require(isinstance(seed, int) and not isinstance(seed, bool),
             "manifest seed must be an integer")
    algorithms, cases = manifest.get("algorithms"), manifest.get("cases")
    _require(isinstance(algorithms, list) and bool(algorithms)
             and all(isinstance(name, str) for name in algorithms), "unknown algorithms")
    _require(set(algorithms) <= SUPPORTED_ALGORITHMS,
             f"unknown algorithms: {sorted(set(algorithms) - SUPPORTED_ALGORITHMS)!r}")
    _require(isinstance(cases, list) and bool(cases)
             and all(isinstance(case_id, str) for case_id in cases),
             "manifest cases must be a non-empty list")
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
    _require(isinstance(catalogue, dict), "fixture catalogue must be an object")
    _require(catalogue.get("license") == reference["license"] == fx.LICENCE, "licence mismatch")
    _require(catalogue.get("revision") == reference["revision"] == fx.PINNED_REVISION,
             "revision mismatch")
    raw_entries = catalogue.get("fixtures")
    _require(isinstance(raw_entries, list) and bool(raw_entries),
             "fixture catalogue has no fixtures")
    entries: dict[str, dict[str, Any]] = {}
    for entry in raw_entries:
        _require(isinstance(entry, dict) and isinstance(entry.get("case"), str),
                 "invalid fixture catalogue entry")
        entries[entry["case"]] = entry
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


def _reasons_for_row(oracle: int | None, gap: float | None) -> dict[str, str]:
    reasons = {
        "verification_coverage": (
            "synthetic fixtures declare no verification gates; the outcome comes from the "
            "independent fixture truth table"
        ),
        "tree_sha": "synthetic fixture evaluation creates no Git integration tree",
    }
    if oracle is None:
        reasons["oracle_optimum"] = (
            "the independent truth table leaves the optimum unknown because an inconclusive "
            "order could exceed the best passing order"
        )
        reasons["oracle_gap_percent"] = "oracle optimum is unknown"
    elif gap is None:
        reasons["oracle_gap_percent"] = "oracle gap is undefined when oracle_optimum is 0"
    return reasons


def _run_case(fixture: dict[str, Any], algorithm: str, *, budget: int, seed: int,
              ordering: str, cache: dict[str, str],
              cache_mode: str) -> dict[str, Any]:
    started_at = time.perf_counter()
    started_cpu = time.process_time()
    base = benchmark_adapters.run_algorithm(
        algorithm, fixture, budget=budget, seed=seed, ordering=ordering,
        cache=cache, cache_mode=cache_mode)
    elapsed_seconds = max(time.perf_counter() - started_at, 0.0)
    cpu_seconds = max(time.process_time() - started_cpu, 0.0)
    case_id = str(fixture.get("case", base.get("case", "")))
    oracle = base.get("oracle_optimum")
    lower = int(base["lower_bound"])
    upper = int(base["upper_bound"])
    gap = None if oracle in (None, 0) else round(100.0 * (oracle - lower) / oracle, 4)
    outcome = str(base.get("verification_outcome") or "UNRESOLVED")
    status = str(base.get("status") or "UNKNOWN")
    if outcome == "UNSUPPORTED" and status == "PASS":
        status = "UNKNOWN"
    reasons = _reasons_for_row(oracle, gap)
    row: dict[str, Any] = {
        "case": case_id,
        "algorithm": algorithm,
        "status": status,
        "verification_outcome": outcome,
        "verification_coverage": None,
        "verification_coverage_reason": reasons["verification_coverage"],
        "selected_ids": list(base.get("selected_ids") or []),
        "lower_bound": lower,
        "upper_bound": upper,
        "oracle_optimum": oracle,
        "oracle_gap_percent": gap,
        "evaluations": int(base.get("evaluations", 0)),
        "cpu_seconds": round(cpu_seconds, 6),
        "elapsed_seconds": round(elapsed_seconds, 6),
        "cache_mode": base.get("cache_mode") or cache_mode,
        "cache_hits": int(base.get("cache_hits", 0)),
        "tree_sha": None,
        "tree_sha_reason": reasons["tree_sha"],
        "budget": int(base.get("budget", budget)),
        "derived": bool(
            fixture.get("derived", fixture.get("metadata", {}).get("derived", False))
        ),
        "reasons": reasons,
    }
    if oracle is None:
        row["oracle_optimum_reason"] = reasons["oracle_optimum"]
    if gap is None:
        row["oracle_gap_percent_reason"] = reasons["oracle_gap_percent"]
    if base.get("notes"):
        row["notes"] = list(base["notes"])
    if base.get("alias_of") is not None:
        row["alias_of"] = base["alias_of"]
    return row


def _provenance(manifest: dict[str, Any], validated: dict[str, Any], *,
                cache_mode: str, cache_hits: int) -> dict[str, Any]:
    reference = manifest.get("fixture_catalogue") or {}
    try:
        rco_version: str | None = metadata.version("rco")
    except metadata.PackageNotFoundError:
        rco_version = None
    return {
        "manifest": manifest.get("name", ""),
        "suite": manifest.get("suite", "smoke"),
        "mode": "offline",
        "seed": validated["seed"],
        "budget": validated["budget"],
        "policy": {"network": False, "ordering": validated["ordering"]},
        "algorithms": list(validated["algorithms"]),
        "cases": list(validated["cases"]),
        "fixture_catalogue": {
            key: reference.get(key) for key in ("path", "checksum", "license", "revision")
        },
        "sha256": reference.get("checksum"),
        "license": reference.get("license") or fx.LICENCE,
        "source": manifest.get("source") or "generated in-repo; offline synthetic fixtures",
        "fixture_schema": fx.SCHEMA_ID,
        "fixture_license": fx.LICENCE,
        "fixture_revision": fx.PINNED_REVISION,
        "oracle_source": "independent truth tables in rco.benchmarks.fixtures",
        "cache_mode": cache_mode,
        "cache_hits": cache_hits,
        "environment": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.system(),
            "rco": rco_version,
        },
    }


def run_manifest(manifest: dict[str, Any], *, output_dir: Path) -> dict[str, Any]:
    validated = validate_manifest(manifest)
    fixtures = _fixtures_for_seed(validated["seed"])
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    cache_path = output / "benchmark-cache.json"
    loaded = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    if not isinstance(loaded, dict):
        loaded = {}
    cache = dict(loaded)
    cache_mode = "warm" if loaded else "cold"
    results = []
    for case_id in validated["cases"]:
        fixture = fixtures[case_id]
        for algorithm in validated["algorithms"]:
            results.append(_run_case(
                fixture, algorithm, budget=validated["budget"], seed=validated["seed"],
                ordering=validated["ordering"], cache=cache, cache_mode=cache_mode))
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
    provenance = _provenance(
        manifest, validated, cache_mode=cache_mode,
        cache_hits=sum(row["cache_hits"] for row in results))
    report = {"schema_version": REPORT_SCHEMA_VERSION, "results": results,
              "provenance": provenance}
    (output / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    _write_report_csv(output / "report.csv", report)
    _write_report_markdown(output / "report.md", report)
    return report


def _cell(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return " ".join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True)
    return "null" if value is None else str(value)


def _write_report_csv(path: Path, report: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=REPORT_COLUMNS)
        writer.writeheader()
        for row in report["results"]:
            writer.writerow({column: _cell(row.get(column)) for column in REPORT_COLUMNS})


def _write_report_markdown(path: Path, report: dict[str, Any]) -> None:
    provenance = report.get("provenance", {})
    lines = [
        "# Benchmark report",
        "",
        f"- manifest: {provenance.get('manifest', '')}",
        f"- suite: {provenance.get('suite', '')}",
        f"- mode: {provenance.get('mode', 'offline')}",
        f"- budget: {provenance.get('budget', '')}",
        f"- seed: {provenance.get('seed', '')}",
        f"- cache: {provenance.get('cache_mode', '')} "
        f"({provenance.get('cache_hits', 0)} hits)",
        f"- oracle source: {provenance.get('oracle_source', '')}",
        "",
        "| " + " | ".join(REPORT_COLUMNS) + " |",
        "| " + " | ".join("---" for _ in REPORT_COLUMNS) + " |",
    ]
    for row in report["results"]:
        cells = [_cell(row.get(column)).replace("|", "\\|") for column in REPORT_COLUMNS]
        lines.append("| " + " | ".join(cells) + " |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
