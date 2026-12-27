from dataclasses import replace

import pytest

from rco import git_ops
from rco.runner import run_optimize
from tests.conftest import make_config
from tests.fixtures import build_all_compatible, build_textual_conflict


def run(repo, output, *, preview=True, policy="final", gate="test -d src"):
    config = make_config(gate, policy=policy, mode="exact", object_integration=preview)
    return run_optimize(
        repo_path=str(repo),
        base_ref=None,
        config_path=None,
        config=config,
        output_dir=output,
    )[0]


def test_preview_preserves_every_parent_and_repeated_heads(repo_factory, tmp_path):
    repo = repo_factory(build_all_compatible)
    base = repo.head()
    pairs = tuple((pr, repo.head(f"pr/{pr}")) for pr in ("2", "1", "2", "3"))
    path = tmp_path / "compare"
    preview = git_ops.integrate_objects(repo.path, path, base, pairs)
    assert preview is not None and not path.exists()
    git_ops.create_worktree(repo.path, base, path)
    try:
        regular = git_ops.integrate(repo.path, path, base, pairs)
        assert regular.ok and preview.states == regular.states
        assert preview.states[2].commit == preview.states[1].commit
    finally:
        git_ops.remove_worktree(repo.path, path)
    assert repo.head() == base


@pytest.mark.parametrize("builder", [build_all_compatible, build_textual_conflict])
def test_preview_search_and_cold_export_agree(repo_factory, tmp_path, builder):
    repo = repo_factory(builder)
    normal = run(repo, tmp_path / "regular", preview=False)
    fast = run(repo, tmp_path / "objects")
    assert fast["release_candidate"]["verified"]
    assert normal["selected_prs"] == fast["selected_prs"]
    assert normal["release_candidate"]["result_sha"] == fast["release_candidate"]["result_sha"]
    assert fast["accounting"]["object_steps"] > 0
    if builder == build_textual_conflict:
        assert fast["accounting"]["object_fallbacks"] > 0
    assert fast["accounting"]["git_merges"] >= fast["selected_count"]
    assert (
        fast["accounting"]["profile"]["inclusive"]["object_integration"]["calls"]
        == (fast["accounting"]["physical_calls"])
    )
    assert (
        make_config("test -d src").environment_digest()
        != make_config("test -d src", object_integration=True).environment_digest()
    )


def test_preview_disagreement_cannot_prove_or_export(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(build_all_compatible)
    real = git_ops.integrate_objects

    def wrong_history(repo, wt, base, order):
        return replace(real(repo, wt, base, order), head_sha=base)

    monkeypatch.setattr(git_ops, "integrate_objects", wrong_history)
    report = run(repo, tmp_path / "out")
    assert not report["exported_ref"]
    assert report["verification_result"] == "UNRESOLVED"
    assert report["search"]["status"] == "UNKNOWN"


def test_preview_confirms_negative_gates_and_skips_incremental(repo_factory, tmp_path):
    repo = repo_factory(build_all_compatible)
    report = run(repo, tmp_path / "out", gate="test ! -e src/pkg/alpha.py")
    assert report["accounting"]["object_rechecks"] > 0
    assert report["selected_prs"] == ["2", "3"]
    cold = run(repo, tmp_path / "incremental", policy="incremental")
    assert "object_integration" not in cold["accounting"]["profile"]["inclusive"]


def test_unsupported_git_falls_back(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(build_all_compatible)
    run_git = git_ops.run_git

    def old_git(args, *rest, **kwargs):
        if args[0] == "merge-tree":
            raise git_ops.GitError("unsupported")
        return run_git(args, *rest, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", old_git)
    report = run(repo, tmp_path / "out")
    assert report["selected_count"] == 3
    assert report["accounting"]["object_fallbacks"] == 1
