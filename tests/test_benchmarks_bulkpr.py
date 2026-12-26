from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from rco.benchmarks import run_manifest
from rco.benchmarks.adapters import (
    ALGORITHMS,
    adapter_names,
    get_adapter,
    opt_in_adapter_names,
)
from rco.benchmarks.fixtures import BULKPR_ADAPTER, BULKPR_FORMAT, BULKPR_UPSTREAM


def _fixture(policy: str = "incremental") -> dict:
    return {"schema_version": 1, "cases": [{
        "id": "synthetic-bulkpr-1", "repository": "example/synthetic",
        "base_sha": "1" * 40,
        "pr_heads": [
            {"id": "pr-a", "sha": "a" * 40, "ref": "refs/pull/1/head"},
            {"id": "pr-b", "sha": "b" * 40, "ref": "refs/pull/2/head"},
        ],
        "public_gates": ["python -m pytest -q"], "policy": policy,
        "oracle": {"optimal_ids": ["pr-a", "pr-b"],
                   "hidden_gates": ["python -m pytest hidden"],
                   "hidden_marker": "do-not-leak-hidden-marker"},
    }]}


def _write_manifest(tmp_path: Path, fixture: dict | None = None,
                    **overrides) -> tuple[dict, str]:
    payload = fixture if fixture is not None else _fixture()
    path = tmp_path / "normalized-test-v1.json"
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    manifest = {
        "version": 1, "adapter": "bulkpr", "format": "normalized-test-v1",
        "track": "oracle-aware",
        "offline": True, "mode": "offline", "fixture": str(path), "sha256": digest,
        "licence": "CC BY 4.0", "policy": payload["cases"][0]["policy"],
        "seed": 17, "budget": 8,
    }
    manifest.update(overrides)
    return manifest, digest


def test_happy_path_records_fixture_digest_and_upstream_provenance(tmp_path):
    assert (BULKPR_ADAPTER, BULKPR_FORMAT) == ("bulkpr", "normalized-test-v1")
    assert get_adapter("bulkpr").name == "bulkpr" and "bulkpr" in opt_in_adapter_names()
    assert adapter_names() == ALGORITHMS
    manifest, digest = _write_manifest(tmp_path)
    output_dir = tmp_path / "results"
    report = run_manifest(manifest, output_dir=output_dir)
    assert report["adapter"] == "bulkpr" and report["format"] == "normalized-test-v1"
    assert report["results"] and all(row["evaluations"] <= 8 for row in report["results"])
    assert report["provenance"]["sha256"] == digest
    assert report["provenance"]["fixture_sha256"] == digest
    assert report["provenance"]["policy"]["protocol"] == "incremental"
    assert "do-not-leak-hidden-marker" not in json.dumps(report)
    assert json.loads((output_dir / "report.json").read_text(encoding="utf-8")) == report
    assert (output_dir / "report.csv").is_file() and (output_dir / "report.md").is_file()
    upstream = report["provenance"]["upstream"]
    assert upstream["repository"] == "Eureka246/BulkPR-Bench-Release"
    assert upstream["commit"] == "d0483b579f699f0487d6382fc38f3bc8a42e0190"
    assert BULKPR_UPSTREAM["pinned_commit"] == upstream["commit"]
    assert upstream["licence"] == "CC BY 4.0" and upstream["license_file"] == "LICENSE-DATA"
    assert upstream["protocol"] == "README" and upstream["checksums"] == "CHECKSUMS.sha256"


def test_sha256_mismatch_raises_before_scoring(tmp_path, monkeypatch):
    manifest, _ = _write_manifest(tmp_path, sha256="0" * 64)
    output_dir = tmp_path / "results"
    monkeypatch.setattr("rco.benchmarks.api._run_case",
                        lambda *a, **k: pytest.fail("scored before validation"))
    with pytest.raises(ValueError, match="checksum|digest|sha256"):
        run_manifest(manifest, output_dir=output_dir)
    assert not output_dir.exists()


def test_policy_mismatch_raises_before_scoring(tmp_path, monkeypatch):
    manifest, _ = _write_manifest(tmp_path, fixture=_fixture(policy="final"))
    manifest["policy"] = "incremental"
    output_dir = tmp_path / "results"
    monkeypatch.setattr("rco.benchmarks.api._run_case",
                        lambda *a, **k: pytest.fail("scored before validation"))
    with pytest.raises(ValueError, match="policy|incremental|protocol"):
        run_manifest(manifest, output_dir=output_dir)
    assert not output_dir.exists()


def test_blocked_upstream_status_has_reproducible_next_step(tmp_path):
    manifest, _ = _write_manifest(tmp_path)
    report = run_manifest(manifest, output_dir=tmp_path / "results")
    upstream = report["provenance"]["upstream"]
    assert report["status"] == "BLOCKED" and report["blocked"] is True
    assert upstream["status"] == "BLOCKED" and upstream["blocked"] is True
    next_step = upstream["next_step"]
    assert "git clone" in next_step and "CHECKSUMS.sha256" in next_step
    assert "d0483b579f699f0487d6382fc38f3bc8a42e0190" in next_step
    assert upstream["reproducible_next_step"] == next_step
    assert "blocked" in upstream["reason"].lower()


def test_scoring_truth_comes_only_from_fixture_oracle(tmp_path, monkeypatch):
    """A solver order outside the declared oracle must not become passing truth."""
    manifest, _ = _write_manifest(tmp_path)
    from rco.benchmarks import api as benchmark_api

    def non_oracle_row(fixture, algorithm, *, budget, seed, ordering, cache, cache_mode):
        return {
            "case": fixture["case"], "algorithm": algorithm, "status": "FEASIBLE",
            "verification_outcome": "PASS", "verification_coverage": None,
            "selected_ids": ["pr-b"], "lower_bound": 1, "upper_bound": 2,
            "oracle_optimum": 2, "oracle_gap_percent": 50.0, "evaluations": 1,
            "cpu_seconds": 0.0, "elapsed_seconds": 0.0, "cache_mode": cache_mode,
            "cache_hits": 0, "tree_sha": None, "budget": budget, "derived": False,
            "reasons": {"verification_coverage": "", "tree_sha": ""},
        }

    monkeypatch.setattr(benchmark_api, "_run_case", non_oracle_row)
    with pytest.raises(ValueError, match="invalid passing order"):
        run_manifest(manifest, output_dir=tmp_path / "results")
    witness = json.loads(
        (tmp_path / "results" / "frozen_witness.json").read_text(encoding="utf-8"))
    assert [row["selected_ids"] for row in witness["rows"]] == [["pr-b"], ["pr-b"]]


def test_scoring_accepts_oracle_order_and_empty_base_order(tmp_path):
    manifest, _ = _write_manifest(tmp_path)
    report = run_manifest(manifest, output_dir=tmp_path / "results")
    rows = {row["algorithm"]: row for row in report["frozen_score"]["rows"]}
    assert rows["adaptive"]["order"] == ["pr-a", "pr-b"]
    assert rows["adaptive"]["status"] == "OPTIMAL"
    assert rows["fifo"]["order"] == []
    assert rows["fifo"]["status"] == "UNKNOWN"


def test_track_is_echoed_for_both_supported_tracks(tmp_path):
    for track in ("oracle-aware", "blind"):
        manifest, _ = _write_manifest(tmp_path, track=track)
        output_dir = tmp_path / f"results-{track}"
        report = run_manifest(manifest, output_dir=output_dir)
        assert report["track"] == track
        assert report["provenance"]["track"] == track
        stored = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
        assert stored["track"] == track


def test_missing_or_unknown_track_is_rejected(tmp_path):
    manifest, _ = _write_manifest(tmp_path)
    missing = dict(manifest)
    missing.pop("track")
    with pytest.raises(ValueError, match="track"):
        run_manifest(missing, output_dir=tmp_path / "missing")
    for bad in ("unknown", "", None, "ORACLE-AWARE", "blind "):
        manifest, _ = _write_manifest(tmp_path, track=bad)
        with pytest.raises(ValueError, match="track"):
            run_manifest(manifest, output_dir=tmp_path / "bad")


def test_oracle_aware_rejects_solver_witness_mismatch(tmp_path, monkeypatch):
    manifest, _ = _write_manifest(tmp_path)
    from rco.benchmarks import api as benchmark_api

    def wrong_witness(fixture, algorithm, *, budget, seed, ordering, cache, cache_mode):
        return {
            "case": fixture["case"], "algorithm": algorithm, "status": "OPTIMAL",
            "verification_outcome": "PASS", "verification_coverage": None,
            "selected_ids": ["pr-a"], "lower_bound": 1, "upper_bound": 2,
            "oracle_optimum": 2, "oracle_gap_percent": 50.0, "evaluations": 1,
            "cpu_seconds": 0.0, "elapsed_seconds": 0.0, "cache_mode": cache_mode,
            "cache_hits": 0, "tree_sha": None, "budget": budget, "derived": False,
            "reasons": {"verification_coverage": "", "tree_sha": ""},
        }

    monkeypatch.setattr(benchmark_api, "_run_case", wrong_witness)
    with pytest.raises(ValueError, match="oracle-aware validation failed.*optimal_ids"):
        run_manifest(manifest, output_dir=tmp_path / "results")


def test_blind_public_input_excludes_hidden_oracle_and_sentinel(tmp_path):
    fixture = _fixture()
    fixture["cases"][0]["oracle"]["hidden_marker"] = "NEVER-EXPOSE-HIDDEN-ORACLE-123"
    fixture["cases"][0]["metadata"] = {"nickname": "public-case"}
    manifest, _ = _write_manifest(tmp_path, fixture=fixture, track="blind")
    output_dir = tmp_path / "results"
    report = run_manifest(manifest, output_dir=output_dir)

    public = Path(report["public_input_path"])
    assert public.is_dir()
    files = [path for path in public.rglob("*") if path.is_file()]
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "NEVER-EXPOSE-HIDDEN-ORACLE-123" not in text
        assert "optimal_ids" not in text
        assert "hidden_gates" not in text
        assert "do-not-leak-hidden-marker" not in text
    payload = json.loads((public / "public-manifest.json").read_text(encoding="utf-8"))
    case = payload["cases"][0]
    assert case["base_sha"] == "1" * 40
    assert [head["sha"] for head in case["pr_heads"]] == ["a" * 40, "b" * 40]
    assert case["public_gates"] == ["python -m pytest -q"]
    assert case["metadata"] == {"nickname": "public-case"}
    assert "oracle" not in case

    output = Path(report["output_dir"])
    assert output == output_dir and output.is_dir()
    assert output.resolve() != public.resolve()
    assert not public.is_relative_to(output)
    assert not output.is_relative_to(public)


def test_blind_witness_frozen_before_scoring_and_scoring_phase_is_ordered(tmp_path, monkeypatch):
    from rco.benchmarks import api as benchmark_api

    manifest, _ = _write_manifest(tmp_path, track="blind")
    events: list[str] = []
    real_run_case = benchmark_api._run_case
    real_score = benchmark_api.score_frozen

    def observed_run_case(*args, **kwargs):
        events.append("optimize")
        return real_run_case(*args, **kwargs)

    def observed_score(witness_path, truth):
        witness = Path(witness_path)
        assert witness.is_file()
        events.append("score")
        payload = json.loads(witness.read_text(encoding="utf-8"))
        assert [row["algorithm"] for row in payload["rows"]] == ["fifo", "adaptive"]
        return real_score(witness_path, truth)

    monkeypatch.setattr(benchmark_api, "_run_case", observed_run_case)
    monkeypatch.setattr(benchmark_api, "score_frozen", observed_score)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    assert report["witness_frozen_before_scoring"] is True
    assert events and events[-1] == "score"
    assert events[:-1] and all(event == "optimize" for event in events[:-1])
    witness = tmp_path / "results" / "frozen_witness.json"
    assert witness.is_file()


def test_blind_report_does_not_overclaim_process_level_isolation(tmp_path):
    manifest, _ = _write_manifest(tmp_path, track="blind")
    report = run_manifest(manifest, output_dir=tmp_path / "results")
    serialized = json.dumps(report).lower()
    assert "proves process-level isolation" not in serialized
    assert "process-level isolation" not in serialized
    assert "process isolation" not in serialized
    assert report.get("process_isolated") is not True
    assert report["public_input_check"]["method"] == "byte-scan"
    assert report["public_input_check"]["scope"] == "public input file contents only"


def test_bulkpr_honours_manifest_incremental_and_canonical_order_requirement(tmp_path):
    fixture = _fixture()
    fixture["cases"][0]["ordering"] = "canonical"
    manifest, _ = _write_manifest(tmp_path, fixture=fixture, ordering="canonical")
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    assert report["requirements_compatible"] is True
    assert report["incompatibilities"] == []
    for row in report["results"]:
        assert row["requirements_compatible"] is True and not row.get("incompatibilities")
        requirements = row["bulkpr_requirements"]
        assert requirements["policy"] == "incremental"
        assert requirements["ordering"] == "canonical"
        honored = {item["requirement"] for item in requirements["honored"]}
        assert {"verification_policy", "ordering"} <= honored


def test_bulkpr_honours_declared_fixed_order_in_fixture():
    from rco.benchmarks.adapters import run_algorithm

    fixture = {
        "case": "bulkpr-fixed-order", "base": {"sha": "1" * 40, "passes": True},
        "candidates": [
            {"id": "pr-a", "sha": "a" * 40, "files": {"a.txt": "a"}},
            {"id": "pr-b", "sha": "b" * 40, "files": {"b.txt": "b"}}],
        "policy": "incremental", "ordering": "fixed", "required_order": ["pr-b", "pr-a"],
        "ground_truth": {"oracle_optimum": 2,
                         "passing_orders": [["pr-b"], ["pr-b", "pr-a"]]},
    }
    row = run_algorithm("bulkpr", fixture, budget=8, cache={})

    assert row["requirements_compatible"] is True
    assert row["selected_ids"] == ["pr-b", "pr-a"]
    order_requirement = row["bulkpr_requirements"]["required_order"]
    assert order_requirement == ["pr-b", "pr-a"]
    honored = {item["requirement"] for item in row["bulkpr_requirements"]["honored"]}
    assert {"verification_policy", "ordering", "order"} <= honored


def test_incompatible_rolling_and_order_requirements_are_recorded_not_approximated(tmp_path):
    fixture = _fixture()
    fixture["cases"][0]["rolling"] = True
    fixture["cases"][0]["required_order"] = ["pr-a", "unknown-pr"]
    manifest, _ = _write_manifest(tmp_path, fixture=fixture, rolling=True)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    expected = {"rolling_verification", "order"}
    assert report["requirements_compatible"] is False
    assert expected <= {item["requirement"] for item in report["incompatibilities"]}
    for row in report["results"]:
        assert row["requirements_compatible"] is False and row["incompatible"] is True
        assert row["verification_outcome"] == "UNSUPPORTED"
        assert row["evaluations"] == 0 and row["selected_ids"] == []
        assert expected <= {item["requirement"] for item in row["incompatibilities"]}
        assert any("incompatible BulkPR requirement" in note for note in row.get("notes", []))


def _write_upstream_artifact(tmp_path: Path, *, pin: bool = True,
                             commit: str | None = None) -> dict:
    artifact = tmp_path / "BulkPR-Bench-Release.tar.gz"
    artifact.write_bytes(b"pinned upstream artifact placeholder\n")
    upstream: dict = {
        "artifact": str(artifact),
        "commit": commit or BULKPR_UPSTREAM["pinned_commit"],
    }
    if pin:
        upstream["sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
    return upstream


def _write_official_scorer(tmp_path: Path, *, pin: bool = True) -> dict:
    scorer = tmp_path / "official_scorer.py"
    scorer.write_text("print('official scorer placeholder')\n", encoding="utf-8")
    entry: dict = {"path": str(scorer)}
    if pin:
        entry["sha256"] = hashlib.sha256(scorer.read_bytes()).hexdigest()
    return entry


def _assert_extras_separate(report: dict) -> None:
    assert "official_metrics" in report and "certified_bounds" in report
    assert report["official_metrics"] is not report["certified_bounds"]
    certified = report["certified_bounds"]
    assert certified["source"] == "rco"
    assert len(certified["bounds"]) == len(report["results"])
    for bound, row in zip(certified["bounds"], report["results"], strict=True):
        assert bound["source"] == "rco"
        assert bound["case"] == row["case"] and bound["algorithm"] == row["algorithm"]
        assert (bound["lower_bound"], bound["upper_bound"]) == (
            row["lower_bound"], row["upper_bound"])
    assert "official" not in json.dumps(certified).lower()


def test_report_extras_populated_only_with_official_scorer_and_pinned_artifact(tmp_path):
    upstream = _write_upstream_artifact(tmp_path, pin=True)
    scorer = _write_official_scorer(tmp_path, pin=True)
    manifest, _ = _write_manifest(tmp_path, upstream=upstream, official_scorer=scorer)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    _assert_extras_separate(report)
    official = report["official_metrics"]
    certified = report["certified_bounds"]
    assert official["status"] == "AVAILABLE"
    assert official["available"] is True and official["blocked"] is False
    assert official["populated"] is True and official["metrics"]
    assert official["upstream"]["artifact_sha256"] == upstream["sha256"]
    assert official is not certified
    assert "official" not in json.dumps(certified).lower()


def test_report_extras_blocked_when_official_scorer_missing(tmp_path):
    upstream = _write_upstream_artifact(tmp_path, pin=True)
    manifest, _ = _write_manifest(tmp_path, upstream=upstream)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    _assert_extras_separate(report)
    official = report["official_metrics"]
    assert official["status"] == "BLOCKED"
    assert official["blocked"] is True and official["available"] is False
    assert official["populated"] is False and official["score_claimed"] is False
    assert official["metrics"] == {}
    assert "official BulkPR scorer" in official["reason"]


def test_report_extras_blocked_when_official_scorer_is_only_boolean_declared(tmp_path):
    upstream = _write_upstream_artifact(tmp_path, pin=True)
    manifest, _ = _write_manifest(tmp_path, upstream=upstream, official_scorer=True)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    _assert_extras_separate(report)
    official = report["official_metrics"]
    assert official["status"] == "BLOCKED"
    assert official["blocked"] is True and official["available"] is False
    assert official["populated"] is False and official["score_claimed"] is False
    assert official["metrics"] == {}
    assert "official BulkPR scorer" in official["reason"]


@pytest.mark.parametrize("case", ["unpinned", "wrong_commit", "missing_artifact"])
def test_report_extras_blocked_when_upstream_artifact_not_pinned(tmp_path, case):
    scorer = _write_official_scorer(tmp_path, pin=True)
    if case == "unpinned":
        upstream = _write_upstream_artifact(tmp_path, pin=False)
    elif case == "wrong_commit":
        upstream = _write_upstream_artifact(tmp_path, pin=True, commit="0" * 40)
    else:
        upstream = {"artifact": str(tmp_path / "absent.tar.gz"),
                    "sha256": "a" * 64,
                    "commit": BULKPR_UPSTREAM["pinned_commit"]}
    manifest, _ = _write_manifest(tmp_path, upstream=upstream, official_scorer=scorer)
    report = run_manifest(manifest, output_dir=tmp_path / "results")

    _assert_extras_separate(report)
    official = report["official_metrics"]
    assert official["status"] == "BLOCKED"
    assert official["blocked"] is True and official["available"] is False
    assert official["populated"] is False and official["score_claimed"] is False
    assert official["metrics"] == {}
