import json
import socket
import urllib.request
from pathlib import Path

import pytest

from rco.benchmarks import oss_replay, run_manifest, validate_manifest
from rco.verification import BackendUnavailable
from tests import fixtures

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def fixture_repo(repo_factory):
    return repo_factory(fixtures.build_all_compatible)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("network access attempted")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(urllib.request, "urlopen", deny)


def _manifest(repo, **overrides):
    heads = {str(i): repo.head(f"pr/{i}") for i in (1, 2, 3)}
    verification = {"backend": "local", "policy": "final", "trusted_local": True,
                    "test": ["test -f pyproject.toml"], "image": None, "image_digest": None}
    return {"version": 1, "adapter": "oss-replay", "offline": True,
            "repository": str(repo.path), "base_sha": repo.head("main"), "pr_heads": heads,
            "verification": verification, "ordering": "canonical", "seed": 17, "budget": 8,
            "algorithms": ["fifo", "greedy-small", "random"], **overrides}


def test_identity_trust_and_image_pinning(fixture_repo):
    repo, manifest = fixture_repo, _manifest(fixture_repo)
    assert validate_manifest(manifest)["trusted_local"] is True
    for bad in ("main", "", "0" * 40):
        changes = {"base_sha": bad}, {"pr_heads": {**manifest["pr_heads"], "1": bad}}
        for change in changes:
            with pytest.raises(ValueError):
                validate_manifest(_manifest(repo, **change))
    v = manifest["verification"]
    for broken in ({k: x for k, x in v.items() if k != "trusted_local"},
                   {**v, "trusted_local": "yes"}, {**v, "trusted_local": False}):
        with pytest.raises(ValueError, match="trusted_local"):
            validate_manifest(_manifest(repo, verification=broken))
    container = {**v, "backend": "container", "image": "example:latest"}
    with pytest.raises(ValueError, match=r"digest|image|pin"):
        validate_manifest(_manifest(repo, verification=container))
    container["image"] = "example@sha256:" + "a" * 64
    validated = validate_manifest(_manifest(repo, verification=container))
    assert validated["image_digest"] == "sha256:" + "a" * 64


def test_report_extras_oracle_coverage_and_reproducibility(fixture_repo, tmp_path):
    repo, manifest = fixture_repo, _manifest(fixture_repo)
    refs = fixtures._git(repo.path, "for-each-ref", "refs/heads")
    status = fixtures._git(repo.path, "status", "--porcelain")
    first = run_manifest(manifest, output_dir=tmp_path / "one")
    second = run_manifest(manifest, output_dir=tmp_path / "two")
    assert fixtures._git(repo.path, "for-each-ref", "refs/heads") == refs
    assert fixtures._git(repo.path, "status", "--porcelain") == status == ""
    assert (first["status"], first["blocked"]) == ("COMPLETE", False)
    assert first["oracle_optimum"] is None and first["oracle_gap_percent"] is None
    assert first["reproduce_command"]
    provenance = first["provenance"]
    assert (provenance["base_sha"], provenance["pr_heads"]) == (
        manifest["base_sha"], manifest["pr_heads"])
    for row in first["results"]:
        assert row["budget"] == manifest["budget"]
        assert row["verification_coverage"]["test"] is True
        assert (row["oracle_optimum"], row["oracle_gap_percent"]) == (None, None)
        assert row["lower_bound"] <= row["upper_bound"]
        assert row["tree_sha"]
    first_ids = [(r["algorithm"], r["selected_ids"], r["tree_sha"]) for r in first["results"]]
    second_ids = [(r["algorithm"], r["selected_ids"], r["tree_sha"]) for r in second["results"]]
    assert first_ids == second_ids


def test_manifest_optimization_options_reach_the_run_config(fixture_repo):
    repo, manifest = fixture_repo, _manifest(fixture_repo)
    validated = validate_manifest(manifest)
    assert validated["optimization"] == {}
    assert oss_replay._config(validated).optimization.adaptive.rounds == 0
    assert oss_replay._config(validated).optimization.prefix_pruning is False

    options = {
        "mode": "exact",
        "prefix_pruning": True,
        "object_integration": True,
        "adaptive": {"rounds": 4, "width": 8, "bayesian": True, "overlap_cost": 0.5},
    }
    validated = validate_manifest(_manifest(repo, optimization=options))
    config = oss_replay._config(validated)
    assert config.optimization.mode.value == "exact"
    assert config.optimization.prefix_pruning is True
    assert config.optimization.object_integration is True
    assert config.optimization.adaptive.rounds == 4
    assert config.optimization.adaptive.width == 8
    assert config.optimization.adaptive.overlap_cost == 0.5
    assert config.optimization.max_evaluations == manifest["budget"]
    assert config.optimization.ordering.value == manifest["ordering"]

    assert "budget" not in (validated.get("optimization") or {})
    for bad in (
        {"mode": "exact", "unknown": 1},
        {"workers": 4},
        {"mode": "budgeted", "adaptive": {"rounds": -1}},
        {"max_evaluations": 1},
        {"ordering": "permutation"},
        {"relations": []},
        "fast",
    ):
        with pytest.raises((ValueError, TypeError)):
            validate_manifest(_manifest(repo, optimization=bad))


def test_manifest_optimization_reaches_the_replay_report(fixture_repo, tmp_path):
    repo = fixture_repo
    manifest = _manifest(
        repo,
        algorithms=["adaptive"],
        optimization={"mode": "budgeted", "adaptive": {"rounds": 2, "width": 4}},
    )
    report = run_manifest(manifest, output_dir=tmp_path / "forwarded")
    assert report["status"] == "COMPLETE"
    assert report["provenance"]["optimization"]["adaptive"]["rounds"] == 2
    row = next(r for r in report["results"] if r["algorithm"] == "adaptive")
    assert row["verification_outcome"] == "PASS"


def test_manifest_object_integration_actually_runs_in_the_replay(fixture_repo, tmp_path):
    repo = fixture_repo
    baseline = run_manifest(
        _manifest(repo, algorithms=["exact"], optimization={"mode": "exact",
                                                            "object_integration": False}),
        output_dir=tmp_path / "plain",
    )
    preview = run_manifest(
        _manifest(repo, algorithms=["exact"], optimization={"mode": "exact",
                                                            "object_integration": True}),
        output_dir=tmp_path / "preview",
    )
    assert baseline["status"] == preview["status"] == "COMPLETE"
    plain_row = baseline["results"][0]
    preview_row = preview["results"][0]
    assert plain_row["selected_ids"] == preview_row["selected_ids"]
    assert plain_row["tree_sha"] == preview_row["tree_sha"]
    assert plain_row["object_candidates"] == 0
    assert preview_row["object_candidates"] > 0
    assert (tmp_path / "preview" / "report.csv").is_file()


def test_report_csv_carries_search_stage_accounting_and_adaptive_stats(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_textual_conflict)
    manifest = _manifest(
        repo,
        algorithms=["adaptive"],
        optimization={"adaptive": {"rounds": 2, "width": 4, "sampler": "anneal"}},
    )
    report = run_manifest(manifest, output_dir=tmp_path / "accounting")
    row = next(r for r in report["results"] if r["algorithm"] == "adaptive")
    assert row["adaptive"]["sampler"] == "anneal"
    assert row["adaptive"]["trials"] >= 0 and "operators" in row["adaptive"]
    header = (tmp_path / "accounting" / "report.csv").read_text(encoding="utf-8").splitlines()[0]
    for column in ("git_merges", "test_executions", "object_candidates", "prefix_reuses",
                   "prefix_steps_reused", "orders_pruned"):
        assert column in header
    assert row["git_merges"] >= 0 and row["prefix_reuses"] >= 0
    assert "prefix_reuses" in (tmp_path / "accounting" / "report.md").read_text(encoding="utf-8")


def test_unavailable_artifacts_yield_blocked_status(fixture_repo, tmp_path, monkeypatch):
    report = run_manifest(_manifest(fixture_repo, repository=str(tmp_path / "missing")),
                          output_dir=tmp_path / "blocked")
    assert (report["status"], report["blocked"], report["results"]) == ("BLOCKED", True, [])
    assert report["oracle_optimum"] is None and report["reproduce_command"]
    assert (tmp_path / "blocked" / "report.json").is_file()

    class Unavailable:
        def __init__(self, *args, **kwargs):
            raise BackendUnavailable("no container engine")

    monkeypatch.setattr(oss_replay, "Verifier", Unavailable)
    report = run_manifest(_manifest(fixture_repo), output_dir=tmp_path / "no-engine")
    assert (report["status"], report["blocked"], report["results"]) == ("BLOCKED", True, [])


def test_checked_in_real_manifest_validates_offline():
    manifest = json.loads(
        (ROOT / "benchmarks" / "cstp_oss_replay_manifest.json").read_text(encoding="utf-8")
    )
    validated = validate_manifest(manifest)
    # The mirror lives in gitignored benchmark-data/: present locally after a replay, absent
    # in CI. Validation must hold either way; only the ready flag may differ.
    assert isinstance(validated["repository_ready"], bool)
    assert validated["base_sha"] == "7d68f8118b9099d680cbdaebad55c233cee5071a"
    assert len(validated["pr_heads"]) == 24
    assert validated["algorithms"] == ["fifo", "greedy-small", "random", "adaptive", "exact"]
    assert validated["optimization"]["adaptive"]["sampler"] == "anneal"
    assert validated["optimization"]["prefix_pruning"] is True
    assert validated["optimization"]["object_integration"] is True
    assert validated["image_digest"].startswith("sha256:")
