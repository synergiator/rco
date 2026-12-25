"""Integration tests over real Git fixtures: snapshot, merge, verification, search, report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome, Status
from rco.runner import (
    RunError,
    Verifier,
    build_report,
    render_markdown,
    run_optimize,
    verify_candidate,
)
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def config_for(
    *,
    policy: str = "final",
    ordering: str = "canonical",
    mode: str = "budgeted",
    relations: list[dict] | None = None,
    workers: int = 1,
    optimization: dict | None = None,
    **verification,
) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "policy": policy,
                "backend": "local",
                "test": [PYTEST_COMMAND],
                **verification,
            },
            "optimization": {
                "ordering": ordering,
                "mode": mode,
                "workers": workers,
                "relations": relations or [],
                **(optimization or {}),
            },
        }
    )


def optimize(repo: Path, config: RunConfig, tmp_path: Path, name: str = "out"):
    return run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / name,
    )


# -- snapshot ------------------------------------------------------------------------


def test_snapshot_pins_base_and_pr_heads(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main")
    assert [pr.id for pr in snapshot.prs] == ["1", "2", "3"]
    assert snapshot.base_sha == repo.head("main")
    for pr in snapshot.prs:
        assert pr.sha == repo.head(f"pr/{pr.id}")
        assert pr.changed_files
    assert snapshot.repo_identity == str(repo)


def test_snapshot_excludes_and_records_reasons(repo_factory):
    repo = repo_factory(fixtures.build_textual_conflict)
    snapshot = git_ops.snapshot_local(repo, "main", exclude=["2"])
    assert [pr.id for pr in snapshot.prs] == ["1", "3"]
    assert snapshot.excluded[0].id == "2"
    assert "excluded" in snapshot.excluded[0].reason
    assert snapshot.total_open_prs == 3


def test_snapshot_include_list_restricts_population(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main", include=["2"])
    assert [pr.id for pr in snapshot.prs] == ["2"]
    assert len(snapshot.excluded) == 2


def test_snapshot_missing_base_raises(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    with pytest.raises(git_ops.GitError, match="cannot resolve"):
        git_ops.snapshot_local(repo, "does-not-exist")


# -- integration ---------------------------------------------------------------------


def test_integration_merges_in_order_and_preserves_content(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main")
    worktree = tmp_path / "wt"
    git_ops.create_worktree(repo, snapshot.base_sha, worktree)
    try:
        order = tuple((pr.id, pr.sha) for pr in snapshot.prs)
        result = git_ops.integrate(repo, worktree, snapshot.base_sha, order)
        assert result.ok
        assert len(result.states) == 3
        # Content preservation, not just exit codes.
        for name in ("alpha", "beta", "gamma"):
            assert (worktree / "src" / "pkg" / f"{name}.py").exists()
        assert (worktree / "src" / "pkg" / "core.py").exists()
        # Ancestry: each merge commit has the previous state as first parent.
        for state in result.states:
            parents = git_ops.run_git(["rev-list", "--parents", "-n", "1", state.commit], worktree)
            assert len(parents.stdout.split()) == 3
    finally:
        git_ops.remove_worktree(repo, worktree)


def test_integration_detects_textual_conflict(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_textual_conflict)
    snapshot = git_ops.snapshot_local(repo, "main")
    by_id = snapshot.by_id
    worktree = tmp_path / "wt"
    git_ops.create_worktree(repo, snapshot.base_sha, worktree)
    try:
        result = git_ops.integrate(
            repo, worktree, snapshot.base_sha, (("1", by_id["1"].sha), ("2", by_id["2"].sha))
        )
        assert not result.ok
        assert "src/pkg/shared.py" in result.conflict_files
        assert result.states[-1].pr_id == "2"
        assert not result.states[-1].ok
    finally:
        git_ops.remove_worktree(repo, worktree)


def _integrate_in_worktree(repo, snapshot, tmp_path, name, order, **kwargs):
    worktree = tmp_path / name
    git_ops.create_worktree(repo, snapshot.base_sha, worktree)
    try:
        return git_ops.integrate(repo, worktree, snapshot.base_sha, order, **kwargs)
    finally:
        git_ops.remove_worktree(repo, worktree)


def _prefix_repo(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main")
    full = tuple((pr.id, pr.sha) for pr in snapshot.prs)
    return repo, snapshot, full, snapshot.snapshot_digest()


def _warm(repo, snapshot, tmp_path, store, order, digest):
    return _integrate_in_worktree(
        repo, snapshot, tmp_path, "warm", order, snapshot_digest=digest,
        prefix_store=store, git_version_value=snapshot.git_version,
    )


def test_longest_prefix_reuse_matches_cold_integration_and_cuts_merges(repo_factory, tmp_path):
    repo, snapshot, full, digest = _prefix_repo(repo_factory)
    cold = _integrate_in_worktree(repo, snapshot, tmp_path, "cold", full)
    assert cold.ok and cold.reused_steps == 0 and cold.merge_count == 3
    with Store(tmp_path / "prefix.sqlite3") as store:
        first = _warm(repo, snapshot, tmp_path, store, full[:2], digest)
        assert first.ok and first.merge_count == 2 and store.count_prefixes() == 2
        warmed = _warm(repo, snapshot, tmp_path, store, full, digest)
        assert warmed.ok and warmed.reused_steps == 2 and warmed.merge_count == 1
        assert (warmed.head_sha, warmed.tree_sha) == (cold.head_sha, cold.tree_sha)
        assert store.count_prefixes() == 3


def test_missing_prefix_object_forces_cold_recomputation(repo_factory, tmp_path):
    repo, snapshot, full, digest = _prefix_repo(repo_factory)
    cold = _integrate_in_worktree(repo, snapshot, tmp_path, "cold", full)
    with Store(tmp_path / "prefix.sqlite3") as store:
        _warm(repo, snapshot, tmp_path, store, full[:2], digest)
        recorded = max(store.list_prefixes(digest), key=lambda item: item.step)
        git_ops.run_git(["update-ref", "-d", git_ops.prefix_ref_name(recorded.key)], repo)
        (repo.path / ".git" / "objects" / recorded.commit[:2] / recorded.commit[2:]).unlink()
        result = _warm(repo, snapshot, tmp_path, store, full, digest)
    assert result.ok and result.reused_steps == 0 and result.merge_count == 3
    assert (result.head_sha, result.tree_sha) == (cold.head_sha, cold.tree_sha)


def test_dirty_worktree_falls_back_to_cold_integration(repo_factory, tmp_path):
    repo, snapshot, full, digest = _prefix_repo(repo_factory)
    cold = _integrate_in_worktree(repo, snapshot, tmp_path, "cold", full)
    with Store(tmp_path / "prefix.sqlite3") as store:
        _warm(repo, snapshot, tmp_path, store, full[:2], digest)
        worktree = tmp_path / "dirty"
        git_ops.create_worktree(repo, snapshot.base_sha, worktree)
        try:
            (worktree / "untracked.tmp").write_text("output\n", encoding="utf-8")
            result = git_ops.integrate(
                repo, worktree, snapshot.base_sha, full, snapshot_digest=digest,
                prefix_store=store, git_version_value=snapshot.git_version,
            )
        finally:
            git_ops.remove_worktree(repo, worktree)
    assert result.ok and result.reused_steps == 0 and result.merge_count == 3
    assert (result.head_sha, result.tree_sha) == (cold.head_sha, cold.tree_sha)


def test_report_accounts_prefix_reuse_and_merges(repo_factory, tmp_path, monkeypatch):
    def gate(self, path):
        names = {item.name for item in (path / "src" / "pkg").glob("*.py")}
        outcome = Outcome.PASS
        if {"alpha.py", "beta.py", "gamma.py"} <= names:
            outcome = Outcome.TEST_FAILURE
        return GateResult(outcome, (), detail="gate")

    monkeypatch.setattr(Verifier, "verify", gate)
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = optimize(repo, config_for(mode="exact"), tmp_path)
    accounting = report["accounting"]
    assert accounting["prefix_reuses"] > 0
    assert accounting["prefix_steps_reused"] > 0
    assert accounting["git_merges"] > 0


def test_order_dependence_is_semantic_not_structural(repo_factory, tmp_path):
    """PR 1 renames a symbol and PR 2 consumes it: PR 2 alone fails, the pair passes.

    Both merge orders produce the same tree, so Git alone cannot distinguish them. The ordering
    matters only through verification, which is why the ordering policy is part of the problem.
    """
    repo = repo_factory(fixtures.build_order_dependent)
    snapshot = git_ops.snapshot_local(repo, "main")
    by_id = snapshot.by_id
    results = {}
    for name, order in {
        "forward": (("1", by_id["1"].sha), ("2", by_id["2"].sha)),
        "reverse": (("2", by_id["2"].sha), ("1", by_id["1"].sha)),
    }.items():
        worktree = tmp_path / name
        git_ops.create_worktree(repo, snapshot.base_sha, worktree)
        try:
            results[name] = git_ops.integrate(repo, worktree, snapshot.base_sha, order)
        finally:
            git_ops.remove_worktree(repo, worktree)
    assert results["forward"].ok and results["reverse"].ok
    assert results["forward"].tree_sha == results["reverse"].tree_sha

    config = config_for(policy="final")
    alone = verify_candidate(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        candidates=[("1",), ("2",), ("1", "2")],
        output_dir=tmp_path / "verify",
    )
    assert alone[0].outcome is Outcome.PASS, "PR 1 alone renames the symbol and its test"
    assert alone[1].outcome is Outcome.TEST_FAILURE, "PR 2 alone imports the new name"
    assert alone[2].outcome is Outcome.PASS, "1-then-2 builds"

    final = optimize(repo, config_for(policy="final", mode="exact"), tmp_path, name="final")
    assert final[0]["selected_count"] == 2


# -- end to end ----------------------------------------------------------------------


def test_all_compatible_selects_everything_and_is_optimal(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert result.status is Status.OPTIMAL
    assert report["selected_count"] == 3
    assert report["release_candidate"]["verified"] is True
    assert report["release_candidate"]["tree_sha"]
    assert report["exported_ref"].startswith("refs/rco/verified/")
    # The exported ref exists and matches the reported commit.
    head = git_ops.run_git(["rev-parse", report["exported_ref"]], repo).stdout.strip()
    assert head == report["release_candidate"]["result_sha"]
    # The source repository's working tree is untouched.
    status = git_ops.run_git(["status", "--porcelain"], repo).stdout
    assert status.strip() == ""


def test_textual_conflict_drops_only_one_of_the_pair(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_textual_conflict)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["selected_count"] == 2
    selected = set(report["merge_order"])
    assert "3" in selected
    assert len(selected & {"1", "2"}) == 1
    excluded = {item["id"]: item["reason"] for item in report["excluded_prs"]}
    rejected = {"1", "2"} - selected
    assert len(rejected) == 1
    assert rejected.pop() in excluded


def test_semantic_conflict_is_detected_by_tests_not_git(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_semantic_conflict)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["selected_count"] == 1
    assert result.status is Status.OPTIMAL
    # The pair merges cleanly but fails verification: proof came from tests, not Git.
    snapshot = git_ops.snapshot_local(repo, "main")
    by_id = snapshot.by_id
    worktree = tmp_path / "probe"
    git_ops.create_worktree(repo, snapshot.base_sha, worktree)
    try:
        integration = git_ops.integrate(
            repo, worktree, snapshot.base_sha, (("1", by_id["1"].sha), ("2", by_id["2"].sha))
        )
    finally:
        git_ops.remove_worktree(repo, worktree)
    assert integration.ok


def test_non_monotonic_repair_is_found(repo_factory, tmp_path):
    """The pair {1,2} fails, {1,2,3} passes: no downward-closed search can find this."""
    repo = repo_factory(fixtures.build_non_monotonic_repair)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["selected_count"] == 3, report["search"]
    assert result.status is Status.OPTIMAL


def test_individually_failing_prs_succeed_together(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_jointly_green)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["selected_count"] == 2
    assert result.status is Status.OPTIMAL


def test_broken_pr_is_excluded_with_reason(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_one_broken)
    report, result = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["selected_count"] == 1
    assert "2" not in report["selected_prs"]
    reasons = {item["id"]: item["reason"] for item in report["excluded_prs"]}
    assert "2" in reasons


def test_declared_incompatibility_is_reported_as_such(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = config_for(
        relations=[{"kind": "incompatible", "prs": ["1", "2"]}], mode="budgeted"
    )
    report, _ = optimize(repo, config, tmp_path)
    reasons = {item["id"]: item["reason"] for item in report["excluded_prs"]}
    assert any("incompatibility" in reason for reason in reasons.values())
    assert report["selected_count"] == 2


def test_permutation_ordering_explores_multiple_orders(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_order_dependent)
    config = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {
                "ordering": "permutation",
                "max_permutations_per_subset": 2,
                "workers": 1,
            },
        }
    )
    report, result = optimize(repo, config, tmp_path)
    # Both PRs are individually fine; the canonical order also satisfies the consumer, so the
    # pair is selected.
    assert report["selected_count"] == 2
    assert report["release_candidate"]["verified"] is True


def test_canonical_ordering_records_single_documented_order(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = optimize(repo, config_for(), tmp_path)
    assert report["merge_order"] == report["selected_prs"]
    assert report["merge_order"] == sorted(report["merge_order"], key=lambda item: int(item))


def test_cache_is_reused_on_second_run(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"
    config = config_for()
    first, _ = run_optimize(
        repo_path=str(repo), base_ref="main", config=config, config_path=None, output_dir=output
    )
    second, _ = run_optimize(
        repo_path=str(repo), base_ref="main", config=config, config_path=None, output_dir=output
    )
    assert first["accounting"]["candidate_evaluations"] > 0
    assert second["accounting"]["cache_hits"] > 0
    # A fresh verification always runs, independent of the cache.
    assert second["release_candidate"]["fresh_verification"] is True
    assert second["selected_prs"] == first["selected_prs"]


def test_no_cache_discards_evidence(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"
    config = config_for()
    run_optimize(
        repo_path=str(repo), base_ref="main", config=config, config_path=None, output_dir=output
    )
    rerun, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=output,
        no_cache=True,
    )
    assert rerun["accounting"]["cache_hits"] == 0


def test_cache_is_invalidated_by_environment_change(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"
    config = config_for()
    run_optimize(
        repo_path=str(repo), base_ref="main", config=config, config_path=None, output_dir=output
    )
    changed = config_for(test=[PYTEST_COMMAND + " -x"])
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=changed,
        config_path=None,
        output_dir=output,
    )
    assert report["accounting"]["cache_hits"] == 0


def test_base_failure_blocks_optimization(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["exit 1"],
            }
        }
    )
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.TEST_FAILURE)
    assert report["verification_result"] == "NOT_RUN"
    assert report["selected_count"] == 0
    assert report["release_candidate"] is None
    assert result.status is Status.UNKNOWN


def test_no_gates_refuses_to_pass(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate({"verification": {"backend": "local"}})
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.UNRESOLVED)
    assert report["release_candidate"] is None


def test_github_url_is_rejected_explicitly(tmp_path):
    """A remote URL is refused by the local provider, naming the fix instead of cloning blindly."""
    with pytest.raises(RunError, match="local provider cannot pin"):
        run_optimize(
            repo_path="https://github.com/example/repo",
            base_ref="main",
            config=config_for(),
            config_path=None,
            output_dir=tmp_path / "out",
        )


def test_report_files_and_store_are_written(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"
    report, _ = optimize(repo, config_for(), tmp_path)
    assert (output / "report.json").is_file()
    assert (output / "report.md").is_file()
    persisted = json.loads((output / "report.json").read_text())
    assert persisted["selected_count"] == report["selected_count"]
    markdown = (output / "report.md").read_text()
    assert "# RCO report" in markdown
    with Store(output / "state.sqlite3") as store:
        count = store.count_evaluations(report["snapshot"]["digest"])
        assert count > 0
        assert store.load_snapshot(report["snapshot"]["digest"]) is not None


def test_report_counts_agree(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_textual_conflict)
    report, _ = optimize(repo, config_for(), tmp_path)
    eligible = report["snapshot"]["eligible_prs"]
    assert report["selected_count"] == len(report["selected_prs"])
    assert report["selected_count"] + len(report["excluded_prs"]) == eligible
    assert set(report["selected_prs"]) | {item["id"] for item in report["excluded_prs"]} == {
        pr.id for pr in git_ops.snapshot_local(repo, "main").prs
    }


def test_markdown_renders_every_section(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = optimize(repo, config_for(), tmp_path)
    markdown = render_markdown(report)
    for heading in ("## Result", "## Selected", "## Excluded", "## Release candidate"):
        assert heading in markdown


# -- incremental policy --------------------------------------------------------------


def test_incremental_policy_rejects_broken_intermediate_state(repo_factory, tmp_path):
    """Under incremental, a prefix that fails the gates fails the whole candidate."""
    repo = repo_factory(fixtures.build_jointly_green)
    final = optimize(repo, config_for(policy="final"), tmp_path, name="final")
    incremental = optimize(repo, config_for(policy="incremental"), tmp_path, name="inc")
    assert final[0]["selected_count"] == 2
    assert incremental[0]["selected_count"] == 0
    assert incremental[0]["policies"]["verification"] == "incremental"


def test_incremental_policy_accepts_clean_prefix_chain(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = optimize(repo, config_for(policy="incremental", mode="exact"), tmp_path)
    assert report["selected_count"] == 3
    assert result.status is Status.OPTIMAL


# -- helper coverage -----------------------------------------------------------------


def test_passing_base_without_rc_is_not_reported_as_rc_pass(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = config_for(
        relations=[{"kind": "must_exclude", "prs": ["1", "2", "3"]}]
    )
    report, _ = optimize(repo, config, tmp_path)
    assert report["schema_version"] == 2
    assert report["base_verification"]["outcome"] == str(Outcome.PASS)
    assert report["search_verdict"] in {"NOT_RUN", "UNRESOLVED"}
    assert report["verification_result"] in {"NOT_RUN", "UNRESOLVED"}
    assert report["verification_result"] != str(Outcome.PASS)
    assert report["release_candidate"] is None
    markdown = render_markdown(report)
    assert "| base verification | PASS |" in markdown
    assert "| historical search verdict |" in markdown
    assert "| release-candidate verification |" in markdown
    assert "| release-candidate verification | PASS |" not in markdown


def test_report_contains_the_declared_output_contract(repo_factory, tmp_path):
    """docs/06-runtime-state.md names fields the report must carry."""
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = optimize(repo, config_for(), tmp_path)
    required = {
        "selected_count",
        "selected_prs",
        "excluded_prs",
        "merge_order",
        "search_verdict",
        "verification_result",
        "exported_ref",
    }
    assert required <= set(report)
    assert report["schema_version"] == 2
    assert report["search_verdict"] == str(Outcome.PASS)
    assert report["verification_result"] == str(Outcome.PASS)
    assert {"base_sha", "identity", "base_ref"} <= set(report["repository"])
    assert {"total_open_prs", "eligible_prs"} <= set(report["snapshot"])
    assert {"optimization_status", "lower_bound", "upper_bound", "optimality_gap_percent"} <= set(
        report["search"]
    )
    assert {"candidate_evaluations", "cache_hits", "test_executions"} <= set(report["accounting"])
    assert {"verification", "ordering"} <= set(report["policies"])
    assert isinstance(report["release_candidate"]["result_sha"], str)


def test_ordering_policy_changes_the_optimum_on_real_git(repo_factory, tmp_path):
    """Per-PR ordering cannot help ``final``; under ``incremental`` it decides the prefix chain.

    On this fixture the PRs that consume a renamed symbol are numbered *below* the rename, so
    canonical order fails the prefix chain and an alternative order succeeds. Measured:
    canonical reaches 3, permutation reaches 4.
    """
    repo = repo_factory(fixtures.build_interactions_demo)
    canonical = optimize(
        repo, config_for(policy="incremental", ordering="canonical"), tmp_path, name="canon"
    )
    permutation = optimize(
        repo,
        config_for(
            policy="incremental",
            ordering="permutation",
            optimization={"max_permutations_per_subset": 4},
        ),
        tmp_path,
        name="perm",
    )
    assert canonical[0]["selected_count"] == 3
    assert permutation[0]["selected_count"] == 4
    assert permutation[0]["release_candidate"]["verified"] is True


def test_final_policy_is_order_insensitive_on_the_same_fixture(repo_factory, tmp_path):
    """Git's three-way merge produces identical trees in both orders, so ``final`` is symmetric.

    This documents why ordering policy matters mainly for the incremental policy: for ordinary
    content edits the merge outcome does not depend on order.
    """
    repo = repo_factory(fixtures.build_interactions_demo)
    canonical = optimize(
        repo, config_for(policy="final", ordering="canonical"), tmp_path, name="canon"
    )
    permutation = optimize(
        repo,
        config_for(
            policy="final",
            ordering="permutation",
            optimization={"max_permutations_per_subset": 4},
        ),
        tmp_path,
        name="perm",
    )
    assert canonical[0]["selected_count"] == permutation[0]["selected_count"] == 4


def test_report_proves_infeasibility_only_with_conclusive_evidence(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_one_broken)
    report, _ = optimize(repo, config_for(mode="exact"), tmp_path)
    assert report["search"]["status"] in {"OPTIMAL", "FEASIBLE"}
    # The broken PR is excluded without any claim about a superset containing it.
    excluded = {item["id"] for item in report["excluded_prs"]}
    assert excluded == {"2"}


def test_build_report_marks_unverified_candidate(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = optimize(repo, config_for(), tmp_path)
    stripped = build_report(
        snapshot=git_ops.snapshot_local(repo, "main"),
        config=config_for(),
        result=result,
        base_evaluation=type(
            "E", (), {"outcome": Outcome.PASS, "detail": ""}
        )(),
        evaluator_stats=type(
            "S",
            (),
            {
                "evaluations": 0,
                "cache_hits": 0,
                "test_executions": 0,
                "git_merges": 0,
            },
        )(),
        relations=__import__("rco.optimization", fromlist=["Relations"]).Relations(),
        elapsed_seconds=0.1,
        fresh=None,
        exported_ref=None,
        config_path=None,
    )
    # An incumbent without a fresh PASS must never be reported as a verified RC.
    assert stripped["release_candidate"]["verified"] is False
    assert stripped["release_candidate"]["fresh_verification"] is False
