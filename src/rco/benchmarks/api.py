from __future__ import annotations

import csv
import hashlib
import json
import platform
import shutil
import time
from importlib import metadata
from pathlib import Path
from typing import Any

from rco.benchmarks import adapters as benchmark_adapters
from rco.benchmarks import fixtures as fx
from rco.benchmarks.scorer import score_frozen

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
    # Search-stage accounting: real Git merges, gate steps and the prefix/object stage counters
    # (zero for adapters that do not use the shared evaluator pipeline).
    "git_merges", "test_executions", "object_candidates", "object_steps", "object_fallbacks",
    "object_rechecks", "prefix_reuses", "prefix_steps_reused", "orders_pruned",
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


def validate_bulkpr_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate a bulkpr normalized-test-v1 manifest and fixture before any scoring."""
    _require(isinstance(manifest, dict), "bulkpr manifest must be an object")
    adapter = manifest.get("adapter")
    _require(isinstance(adapter, str) and adapter.strip().lower() == fx.BULKPR_ADAPTER,
             "bulkpr manifest adapter must be 'bulkpr'")
    version = manifest.get("version", manifest.get("schema_version"))
    _require(version == 1 and not isinstance(version, bool), "bulkpr manifest version must be 1")
    _require(manifest.get("format") == fx.BULKPR_FORMAT,
             f"bulkpr manifest format must be {fx.BULKPR_FORMAT!r}")
    mode = manifest.get("mode")
    _require(manifest.get("offline") is True
             or (isinstance(mode, str) and mode.strip().lower() == "offline"),
             "bulkpr manifest must be offline")
    _require(mode is None or str(mode).strip().lower() not in {"online", "network"},
             "bulkpr manifest mode must be offline")
    seed, budget = manifest.get("seed", fx.SMOKE_SEED), manifest.get("budget", 64)
    _require(isinstance(seed, int) and not isinstance(seed, bool)
             and isinstance(budget, int) and not isinstance(budget, bool) and budget > 0,
             "invalid seed or budget")
    raw = manifest.get("fixture", manifest.get("fixture_path", manifest.get("path")))
    path_raw = raw.get("path") if isinstance(raw, dict) else raw
    _require(isinstance(path_raw, str) and bool(path_raw.strip()), "bulkpr missing fixture path")
    path = Path(path_raw)
    path = path if path.is_absolute() or path.is_file() else ROOT / path
    _require(path.is_file(), f"bulkpr fixture not found: {path}")
    raw_sha = manifest.get("sha256") or manifest.get("fixture_sha256") or (
        raw.get("sha256") if isinstance(raw, dict) else None)
    _require(isinstance(raw_sha, str) and bool(raw_sha.strip()), "bulkpr missing sha256 digest")
    licence = manifest.get("licence", manifest.get("license")) or (
        raw.get("licence", raw.get("license")) if isinstance(raw, dict) else None)
    _require(isinstance(licence, str) and bool(licence.strip()), "bulkpr missing licence")
    raw_track = manifest.get("track")
    _require(isinstance(raw_track, str) and raw_track in fx.BULKPR_TRACKS,
             f"bulkpr manifest track {raw_track!r} invalid; expected one of {fx.BULKPR_TRACKS}")
    raw_policy = manifest.get("policy")
    raw_policy = raw_policy.get("policy") if isinstance(raw_policy, dict) else raw_policy
    policy = raw_policy.strip().lower() if isinstance(raw_policy, str) else ""
    _require(policy in fx.BULKPR_POLICIES,
             f"bulkpr manifest policy {raw_policy!r} invalid; expected {fx.BULKPR_POLICIES}")
    fixture = fx.load_normalized_fixture(path)
    for case in fixture["cases"]:
        case_policy = str(case["policy"]).strip().lower()
        _require(case_policy == policy,
                 f"bulkpr policy mismatch for {case['id']!r}: manifest {policy!r} vs "
                 f"fixture {case_policy!r}; protocol requires matching policy")
    digest = fx.file_sha256(path)
    declared = raw_sha.strip().lower().removeprefix("sha256:").strip()
    _require(declared == digest,
             f"bulkpr fixture checksum mismatch: manifest sha256 {declared!r} does not match "
             f"fixture digest {digest}")
    algorithms = manifest.get("algorithms", ["fifo", "adaptive"])
    _require(isinstance(algorithms, list) and bool(algorithms)
             and all(isinstance(name, str) for name in algorithms)
             and set(algorithms) <= SUPPORTED_ALGORITHMS, "bulkpr manifest algorithms invalid")
    return {"fixture_path": path, "fixture": fixture, "sha256": digest, "licence": licence,
            "track": raw_track, "policy": policy, "seed": seed, "budget": budget,
            "algorithms": list(algorithms)}


def validate_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    _require(isinstance(manifest, dict), "manifest must be an object")
    if str(manifest.get("adapter", "")).strip().lower() == "oss-replay":
        from rco.benchmarks.oss_replay import validate_oss_replay_manifest

        return validate_oss_replay_manifest(manifest)
    if str(manifest.get("adapter", "")).strip().lower() == fx.BULKPR_ADAPTER:
        return validate_bulkpr_manifest(manifest)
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
    for key in ("bulkpr_requirements", "incompatibilities", "requirements_compatible",
                "incompatible"):
        if key in base:
            row[key] = base[key]
    return row


def _bulkpr_requirement_payload(case: dict[str, Any],
                                manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    fields = benchmark_adapters.BULKPR_REQUIREMENT_FIELDS
    payload = {key: case[key] for key in fields if key in case}
    if isinstance(manifest, dict):
        manifest_requirements = {key: manifest[key] for key in fields if key in manifest}
        if manifest_requirements:
            payload["manifest_requirements"] = manifest_requirements
    return payload


def _bulkpr_run_ordering(fixture: dict[str, Any]) -> str:
    for source in (fixture, fixture.get("manifest_requirements")):
        if isinstance(source, dict) and source.get("ordering") in {"canonical", "permutation"}:
            return source["ordering"]
    return "canonical"


def _bulkpr_standard_fixture(case: dict[str, Any],
                             manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    candidates = fx.bulkpr_candidates(case)
    ids = {candidate["id"] for candidate in candidates}
    optimal = [str(item) for item in case["oracle"]["optimal_ids"]]
    passing = [optimal] if optimal and all(item in ids for item in optimal) else []
    fixture = {
        "case": str(case["id"]), "base": {"sha": str(case["base_sha"]), "passes": True},
        "candidates": candidates,
        "ground_truth": {"oracle_optimum": len(optimal), "passing_orders": passing},
    }
    fixture.update(_bulkpr_requirement_payload(case, manifest))
    return fixture


_BLIND_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "NEVER-EXPOSE-HIDDEN-ORACLE-123", "optimal_ids", "hidden_gates", "hidden_marker",
)
_BLIND_OMIT = object()


def _bulkpr_hidden_secrets(fixture: dict[str, Any]) -> tuple[str, ...]:
    secrets: list[str] = []
    for case in fixture.get("cases", []):
        oracle = case.get("oracle") if isinstance(case, dict) else None
        if isinstance(oracle, dict):
            marker = oracle.get("hidden_marker")
            if isinstance(marker, str) and marker.strip():
                secrets.append(marker)
    return tuple(dict.fromkeys(secrets))


def _blind_public_value(value: Any, secrets: tuple[str, ...]) -> Any:
    tokens = (*_BLIND_FORBIDDEN_TOKENS, *secrets)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if any(token in str(key) for token in tokens):
                continue
            safe = _blind_public_value(item, secrets)
            if safe is not _BLIND_OMIT:
                cleaned[str(key)] = safe
        return cleaned
    if isinstance(value, list):
        items = [_blind_public_value(item, secrets) for item in value]
        return [item for item in items if item is not _BLIND_OMIT]
    if isinstance(value, str) and any(token in value for token in tokens):
        return _BLIND_OMIT
    return value


def _bulkpr_public_case(case: dict[str, Any], secrets: tuple[str, ...]) -> dict[str, Any]:
    public: dict[str, Any] = {
        "id": str(case["id"]),
        "repository": str(case["repository"]),
        "base_sha": str(case["base_sha"]),
        "pr_heads": case["pr_heads"],
        "public_gates": list(case["public_gates"]),
        "policy": case["policy"],
    }
    for key in benchmark_adapters.BULKPR_REQUIREMENT_FIELDS:
        if key == "policy" or key not in case:
            continue
        cleaned = _blind_public_value(case[key], secrets)
        if cleaned is not _BLIND_OMIT:
            public[key] = cleaned
    if "base_ref" in case:
        public["base_ref"] = case["base_ref"]
    metadata = case.get("metadata")
    if isinstance(metadata, dict):
        cleaned = _blind_public_value(metadata, secrets)
        if isinstance(cleaned, dict) and cleaned:
            public["metadata"] = cleaned
    return public


def _assert_bulkpr_public_input_clean(public_root: Path,
                                      secrets: tuple[str, ...]) -> None:
    tokens = (*_BLIND_FORBIDDEN_TOKENS, *secrets)
    for path in sorted(p for p in public_root.rglob("*") if p.is_file()):
        content = path.read_text(encoding="utf-8", errors="replace")
        if any(token and token in content for token in tokens):
            raise ValueError(
                f"blind public input contains forbidden hidden oracle data: {path}")


def _materialize_bulkpr_public_input(public_root: Path, manifest: dict[str, Any],
                                     validated: dict[str, Any]) -> dict[str, Any]:
    secrets = _bulkpr_hidden_secrets(validated["fixture"])
    cases = [
        _bulkpr_public_case(case, secrets) for case in validated["fixture"]["cases"]
    ]
    metadata: dict[str, Any] = {
        "suite": manifest.get("suite", fx.BULKPR_ADAPTER),
        "licence": validated["licence"],
        "seed": validated["seed"],
        "budget": validated["budget"],
        "policy": validated["policy"],
        "algorithms": list(validated["algorithms"]),
    }
    raw_metadata = manifest.get("metadata")
    if isinstance(raw_metadata, dict):
        cleaned = _blind_public_value(raw_metadata, secrets)
        if isinstance(cleaned, dict):
            metadata.update(cleaned)
    payload = {
        "schema_version": 1,
        "adapter": fx.BULKPR_ADAPTER,
        "format": fx.BULKPR_FORMAT,
        "track": "blind",
        "metadata": metadata,
        "cases": cases,
    }
    if public_root.exists():
        shutil.rmtree(public_root)
    public_root.mkdir(parents=True, exist_ok=True)
    path = public_root / "public-manifest.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _assert_bulkpr_public_input_clean(public_root, secrets)
    return json.loads(path.read_text(encoding="utf-8"))


def _bulkpr_blind_fixture(case: dict[str, Any],
                          manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    fixture = {
        "case": str(case["id"]),
        "base": {"sha": str(case["base_sha"]), "passes": True},
        "candidates": fx.bulkpr_candidates(case),
    }
    fixture.update(_bulkpr_requirement_payload(case, manifest))
    return fixture


def _bulkpr_truth(fixture: dict[str, Any]) -> dict[str, Any]:
    truth: dict[str, Any] = {}
    for case in fixture["cases"]:
        case_id = str(case["id"])
        standard = _bulkpr_standard_fixture(case)
        ids = [candidate["id"] for candidate in standard["candidates"]]
        optimal = [str(item) for item in case["oracle"]["optimal_ids"]]
        # Ground truth comes only from the fixture oracle, never from solver outputs.
        passing = {tuple(order) for order in standard["ground_truth"]["passing_orders"]}
        if standard["base"].get("passes"):
            # Accepting no PRs applies no change and leaves the passing base intact.
            passing.add(())
        truth[case_id] = {"ids": ids, "oracle_optimum": len(optimal),
                          "passing_orders": [list(o) for o in sorted(passing)]}
    return {"cases": truth}


def _freeze_bulkpr_witness(output: Path, results: list[dict[str, Any]]) -> Path:
    witness = output / "frozen_witness.json"
    witness.write_text(json.dumps({"rows": results}, indent=2, sort_keys=True), encoding="utf-8")
    return witness


def _score_bulkpr_witness(witness: Path, fixture: dict[str, Any]) -> dict[str, Any]:
    return score_frozen(witness, _bulkpr_truth(fixture))


def _bulkpr_scoring(output: Path, fixture: dict[str, Any],
                    results: list[dict[str, Any]]) -> dict[str, Any]:
    witness = _freeze_bulkpr_witness(output, results)
    return _score_bulkpr_witness(witness, fixture)


def _validate_bulkpr_oracle_aware(validated: dict[str, Any],
                                  results: list[dict[str, Any]]) -> None:
    optimal = {
        str(case["id"]): [str(item) for item in case["oracle"]["optimal_ids"]]
        for case in validated["fixture"]["cases"]
    }
    for row in results:
        if str(row.get("status", "")).strip().upper() != "OPTIMAL":
            continue
        case_id = str(row.get("case"))
        if case_id not in optimal:
            raise ValueError(
                f"oracle-aware validation failed: case {case_id!r} has no reference oracle")
        expected = optimal[case_id]
        selected = [str(item) for item in row.get("selected_ids") or []]
        if selected != expected:
            raise ValueError(
                f"oracle-aware validation failed for case {case_id!r}: solver witness "
                f"{selected!r} does not match reference optimal_ids {expected!r}")
        lower = row.get("lower_bound")
        if isinstance(lower, int) and not isinstance(lower, bool) and lower != len(expected):
            raise ValueError(
                f"oracle-aware validation failed for case {case_id!r}: OPTIMAL lower bound "
                f"{lower} does not match reference optimum {len(expected)}")


def _run_bulkpr_manifest(manifest: dict[str, Any], *, output_dir: Path) -> dict[str, Any]:
    validated = validate_bulkpr_manifest(manifest)
    cases = validated["fixture"]["cases"]
    repos = {str(case["id"]): str(case["repository"]) for case in cases}
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=True)
    public_input_path: Path | None = None
    if validated["track"] == "blind":
        public_root = output.parent / f"{output.name}-public-input"
        public_payload = _materialize_bulkpr_public_input(public_root, manifest, validated)
        public_input_path = public_root
        fixtures = {
            str(case["id"]): _bulkpr_blind_fixture(case, manifest)
            for case in public_payload["cases"]
        }
    else:
        fixtures = {
            str(case["id"]): _bulkpr_standard_fixture(case, manifest) for case in cases
        }
    cache_path = output / "benchmark-cache.json"
    raw_cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.is_file() else {}
    cache = dict(raw_cache) if isinstance(raw_cache, dict) else {}
    cache_mode = "warm" if cache else "cold"
    results = []
    for case_id, fixture in fixtures.items():
        ordering = _bulkpr_run_ordering(fixture)
        for algorithm in validated["algorithms"]:
            row = _run_case(
                fixture, algorithm, budget=validated["budget"], seed=validated["seed"],
                ordering=ordering, cache=cache, cache_mode=cache_mode)
            row.update(adapter=fx.BULKPR_ADAPTER, repository=repos[case_id],
                       policy=validated["policy"])
            if validated["track"] == "blind":
                row["upper_bound"] = max(
                    int(row["upper_bound"]), len(fixtures[case_id]["candidates"])
                )
            results.append(row)
    if validated["track"] == "oracle-aware":
        _validate_bulkpr_oracle_aware(validated, results)
    cache_path.write_text(json.dumps(cache, indent=2, sort_keys=True), encoding="utf-8")
    witness = _freeze_bulkpr_witness(output, results)
    witness_frozen_before_scoring = witness.is_file()
    scoring = _score_bulkpr_witness(witness, validated["fixture"])
    upstream = fx.bulkpr_upstream_provenance(manifest)
    blocked = bool(upstream.get("blocked"))
    extras = fx.bulkpr_report_extras(manifest, results, upstream=upstream)
    provenance = {
        "manifest": manifest.get("name", ""),
        "suite": manifest.get("suite", fx.BULKPR_ADAPTER),
        "adapter": fx.BULKPR_ADAPTER, "format": fx.BULKPR_FORMAT, "mode": "offline",
        "seed": validated["seed"], "budget": validated["budget"],
        "track": validated["track"],
        "policy": {"network": False, "ordering": validated["policy"],
                   "protocol": validated["policy"]},
        "licence": validated["licence"], "sha256": validated["sha256"],
        "fixture_sha256": validated["sha256"],
        "oracle_source": "normalized-test-v1 oracle; hidden gates and markers excluded",
        "upstream": upstream, "cache_mode": cache_mode,
        "cache_hits": sum(row["cache_hits"] for row in results),
    }
    incompatibilities = [
        {"case": row.get("case"), "algorithm": row.get("algorithm"), **item}
        for row in results for item in row.get("incompatibilities") or []
    ]
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION, "adapter": fx.BULKPR_ADAPTER,
        "format": fx.BULKPR_FORMAT, "track": validated["track"],
        "status": "BLOCKED" if blocked else "COMPLETE",
        "blocked": blocked, "next_step": upstream.get("next_step"), "upstream": upstream,
        "output_dir": str(output),
        "public_input_path": str(public_input_path) if public_input_path is not None else None,
        "witness_frozen_before_scoring": witness_frozen_before_scoring,
        "requirements_compatible": not incompatibilities,
        "incompatibilities": incompatibilities,
        "results": results, "provenance": provenance, "scoring": scoring,
        "frozen_score": scoring, **extras,
    }
    if public_input_path is not None:
        report["public_input_check"] = {
            "method": "byte-scan",
            "scope": "public input file contents only",
            "passed": True,
        }
    (output / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    _write_report_csv(output / "report.csv", report)
    _write_report_markdown(output / "report.md", report)
    return report


run_bulkpr_manifest = _run_bulkpr_manifest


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
    if (isinstance(manifest, dict)
            and str(manifest.get("adapter", "")).strip().lower() == "oss-replay"):
        from rco.benchmarks.oss_replay import run_oss_replay

        return run_oss_replay(manifest, output_dir=Path(output_dir))
    if (isinstance(manifest, dict)
            and str(manifest.get("adapter", "")).strip().lower() == fx.BULKPR_ADAPTER):
        return _run_bulkpr_manifest(manifest, output_dir=Path(output_dir))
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
        f"- track: {provenance.get('track', '')}",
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
