"""Exported candidate refs are immutable, uniquely named and carry replay metadata."""

from __future__ import annotations

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.runner import render_markdown, run_optimize
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def local_config(*, test_command: str = PYTEST_COMMAND) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [test_command]},
            "optimization": {"workers": 1},
        }
    )


def ref_name(repo, config, order):
    snapshot = git_ops.snapshot_local(repo, "main")
    candidate = tuple((pr_id, snapshot.by_id[pr_id].sha) for pr_id in order)
    commit = repo.head(f"pr/{order[0]}")
    return git_ops.verified_ref_name(
        snapshot_digest=snapshot.snapshot_digest(),
        candidate=candidate,
        evidence_identity=config.evidence_identity(),
        commit=commit,
    ), snapshot, candidate, commit


def test_ref_name_uses_full_identity_and_verified_commit(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    config = local_config()
    first, snapshot, _, commit = ref_name(repo, config, ("1", "2"))
    assert first.startswith("refs/rco/verified/")
    assert first.endswith(commit)
    assert "-2prs" not in first
    assert snapshot.base_sha[:8] not in first
    identity_digest = first.removeprefix("refs/rco/verified/").removesuffix(f"-{commit}")
    assert len(identity_digest) == 64

    second, _, _, commit2 = ref_name(repo, config, ("2", "1"))
    assert second != first, "same-size candidates on the same base must not share a ref"
    assert second.endswith(commit2)

    other_evidence = local_config(test_command="true")
    changed, _, _, _ = ref_name(repo, other_evidence, ("1", "2"))
    assert changed != first


def test_export_ref_is_compare_and_create_and_idempotent(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    config = local_config()
    name, _, _, commit = ref_name(repo, config, ("1", "2"))
    other = repo.head("main")

    assert git_ops.export_ref(repo, name, commit) == name
    assert git_ops.run_git(["rev-parse", name], repo).stdout.strip() == commit

    # Re-exporting the same candidate at the same commit is an idempotent success.
    assert git_ops.export_ref(repo, name, commit) == name

    # The same name pointing at a different commit is refused without overwriting.
    with pytest.raises(git_ops.GitError, match="immutable"):
        git_ops.export_ref(repo, name, other)
    assert git_ops.run_git(["rev-parse", name], repo).stdout.strip() == commit


def test_distinct_same_size_candidates_can_both_be_exported(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    config = local_config()
    first, _, _, commit1 = ref_name(repo, config, ("1", "2"))
    second, _, _, commit2 = ref_name(repo, config, ("2", "1"))
    assert first != second
    git_ops.export_ref(repo, first, commit1)
    git_ops.export_ref(repo, second, repo.head("main"))
    assert git_ops.run_git(["rev-parse", first], repo).stdout.strip() == commit1
    assert git_ops.run_git(["rev-parse", second], repo).stdout.strip() == repo.head("main")


def test_optimize_records_export_metadata_and_states_local_only(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = local_config()
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    exported = report["export"]
    assert exported is not None
    assert exported["ref"] == report["exported_ref"]
    assert exported["commit_sha"] == report["release_candidate"]["result_sha"]
    assert len(exported["commit_sha"]) == 40
    assert exported["tree_sha"] == report["release_candidate"]["tree_sha"]
    assert exported["order"] == report["merge_order"]
    assert exported["snapshot_digest"] == report["snapshot"]["digest"]
    assert exported["evidence_identity"] == config.evidence_identity()
    assert exported["local_reference"] is True
    assert exported["published"] is False
    assert "not a publication" in exported["note"]

    snapshot = git_ops.snapshot_local(repo, "main")
    candidate = tuple(
        (pr_id, snapshot.by_id[pr_id].sha) for pr_id in exported["order"]
    )
    expected_ref = git_ops.verified_ref_name(
        snapshot_digest=snapshot.snapshot_digest(),
        candidate=candidate,
        evidence_identity=config.evidence_identity(),
        commit=exported["commit_sha"],
    )
    assert exported["ref"] == expected_ref
    assert git_ops.run_git(
        ["rev-parse", exported["ref"]], repo
    ).stdout.strip() == exported["commit_sha"]

    markdown = render_markdown(report)
    assert "local Git reference only, not publication" in markdown
