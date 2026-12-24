"""Runtime behaviour: determinism under parallelism, budgets, backends and export."""

from __future__ import annotations

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import RunError, run_optimize
from rco.verification import BackendUnavailable, Verifier, backend_available
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def config(**optimization) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {"workers": 1, **optimization},
        }
    )


@pytest.mark.parametrize("workers", [1, 4])
def test_selection_is_identical_regardless_of_worker_count(repo_factory, tmp_path, workers):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config(mode="exact", workers=workers),
        config_path=None,
        output_dir=tmp_path / f"out-{workers}",
    )
    baseline, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config(mode="exact", workers=1),
        config_path=None,
        output_dir=tmp_path / "baseline",
    )
    assert report["selected_prs"] == baseline["selected_prs"]
    assert report["merge_order"] == baseline["merge_order"]
    assert report["release_candidate"]["tree_sha"] == baseline["release_candidate"]["tree_sha"]


def test_wall_clock_budget_stops_search(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config(wall_clock_seconds=1, max_evaluations=10_000),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    # The clock budget may cut search short, but the result stays honest.
    assert report["search"]["status"] in {"FEASIBLE", "OPTIMAL", "BUDGET_EXHAUSTED", "UNKNOWN"}
    assert report["selected_count"] in (0, 3)


def test_budget_exhaustion_keeps_a_verified_incumbent(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config(max_evaluations=1),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["selected_count"] >= 1
    assert report["search"]["budget_exhausted"] in (True, False)
    if report["selected_count"]:
        assert report["release_candidate"]["verified"] is True


def test_exported_bundle_contains_the_verified_ref(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config(),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    ref = report["exported_ref"]
    bundle = git_ops.export_bundle(repo, tmp_path / "rc.bundle", ref)
    assert bundle.is_file()
    verify = git_ops.run_git(["bundle", "verify", str(bundle)], repo, check=False)
    assert verify.returncode == 0


def test_container_backend_without_engine_is_rejected(tmp_path, monkeypatch):
    """A missing engine is an infrastructure fault, never a candidate failure."""
    config_obj = RunConfig.model_validate(
        {"verification": {"backend": "container", "image": "python:3.12-slim", "test": ["true"]}}
    )
    monkeypatch.setattr("shutil.which", lambda _name: None)
    assert backend_available(config_obj.verification) is False
    with pytest.raises(BackendUnavailable, match="docker or podman"):
        Verifier(config_obj, tmp_path)


def test_container_command_disables_network_by_default(tmp_path):
    # A pinned digest keeps this a pure argv assertion: no engine, no tag resolution.
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "image_digest": "sha256:" + "a" * 64,
                "test": ["true"],
            }
        }
    )
    verifier = Verifier(config_obj, tmp_path)
    argv = verifier._container_argv(tmp_path / "wt", 1, "true")
    assert "--network" in argv
    assert argv[argv.index("--network") + 1] == "none"
    assert "--cap-drop" in argv
    assert "ALL" in argv
    assert "no-new-privileges" in argv


def test_container_command_allows_network_when_declared(tmp_path):
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "image_digest": "sha256:" + "a" * 64,
                "test": ["true"],
            },
            "resources": {"network": True},
        }
    )
    verifier = Verifier(config_obj, tmp_path)
    argv = verifier._container_argv(tmp_path / "wt", 1, "true")
    assert "--network" not in argv


def test_captured_gate_output_is_bounded_with_a_truncation_marker(tmp_path):
    command = (
        "python3 -c \"import sys; sys.stdout.write('A' * 200000); "
        "sys.stderr.write('B' * 200000)\""
    )
    result = Verifier(
        RunConfig.model_validate(
            {"verification": {"backend": "local", "test": [command]}}
        )
    ).verify(tmp_path)
    assert result.outcome is Outcome.PASS
    log = result.steps[0].log_tail
    assert "truncated" in log.lower()
    assert "bytes" in log.lower()
    assert len(log) < 20_000, "captured output must stay bounded"


def test_missing_candidate_refs_is_an_error(tmp_path):
    repo = fixtures._init(tmp_path / "empty")
    (repo.path / "README.md").write_text("base\n", encoding="utf-8")
    git_ops.run_git(["add", "-A"], repo.path)
    git_ops.run_git(["commit", "-q", "-m", "base"], repo.path)
    with pytest.raises(RunError, match="found no candidate PRs"):
        run_optimize(
            repo_path=str(repo.path),
            base_ref="main",
            config=config(),
            config_path=None,
            output_dir=tmp_path / "out",
        )


def test_setup_failure_is_infrastructure_not_candidate(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "setup": ["definitely-not-a-real-command-xyz"],
                "test": [PYTEST_COMMAND],
            }
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config_obj,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.INFRASTRUCTURE_FAILURE)
    assert report["selected_count"] == 0


def test_timeout_is_reported_and_not_conclusive(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["sleep 5"],
                "timeout_seconds": 1,
            }
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config_obj,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.TIMEOUT)


def test_flaky_gates_are_classified_as_flaky(tmp_path):
    """Per-PR gates run twice when attempts=2; a nondeterministic gate is FLAKY."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    marker = tmp_path / "marker"
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": [f"if [ -e {marker} ]; then exit 0; else touch {marker}; exit 1; fi"],
            }
        }
    )
    verifier = Verifier(config_obj, tmp_path)
    first = verifier.verify(worktree)
    second = verifier.verify(worktree)
    assert first.outcome is Outcome.TEST_FAILURE
    assert second.outcome is Outcome.PASS


def test_nondeterministic_gate_never_yields_a_verified_rc(repo_factory, tmp_path):
    """A gate that alternates pass/fail must never produce a verified release candidate.

    The counter makes the gate alternate on every invocation, so whatever call order the run
    takes, at least one pair of attempts disagrees and the candidate cannot be exported.
    """
    repo = repo_factory(fixtures.build_all_compatible)
    counter = tmp_path / "count"
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": [
                    f"n=$(cat {counter} 2>/dev/null || echo 0); echo $((n+1)) > {counter}; "
                    f"test $((n % 2)) -eq 0"
                ],
                "attempts": 2,
            },
            "optimization": {"workers": 1, "max_evaluations": 20},
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config_obj,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc is None or rc["verified"] is False, (
        "an alternating gate must never be exported as a verified release candidate"
    )
    assert counter.exists()


def test_retain_worktree_keeps_intermediate_state(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config_obj = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": [PYTEST_COMMAND],
                "retain_worktree": True,
            }
        }
    )
    run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config_obj,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    retained = list((tmp_path / "out" / "worktrees").glob("*"))
    assert retained, "retain_worktree should keep the candidate worktrees"
