"""Search and final independent verification must be one evaluation pipeline.

The defect this pins: ``_fresh_verification`` re-implemented integration and gate execution.
It re-integrated from base and verified only the final state, so under ``incremental`` the export
gate was weaker than the search -- a candidate whose prefix failed during search would still have
passed the fresh check if the final state happened to pass. A second implementation also meant any
classification rule added to one path (attempts, typed merge statuses, prefix identity) could
drift from the other.

The pipeline takes a requested order, pinned snapshot, policy, attempt count and a unique worktree
allocator. Search keeps its evidence-cache wrapper around it; final verification calls it
directly, so the cache is bypassed by construction. A fresh PASS must agree with the integration
tree recorded during search, and a completion disagreement across attempts is FLAKY.
"""

from __future__ import annotations

import pytest

from rco import git_ops, runner
from rco.config import RunConfig
from rco.models import Outcome, Status
from rco.runner import (
    CandidateEvaluator,
    WorktreeAllocator,
    _fresh_verification,
    evaluate_candidate,
    run_optimize,
)
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures

PR_FILES = {"alpha.py", "beta.py", "gamma.py"}


def config_for(
    *,
    policy: str = "final",
    mode: str = "exact",
    attempts: int = 1,
    max_evaluations: int = 400,
) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["true"],
                "policy": policy,
                "attempts": attempts,
            },
            "optimization": {
                "mode": mode,
                "ordering": "canonical",
                "workers": 1,
                "max_evaluations": max_evaluations,
            },
        }
    )


def pr_count(path) -> int:
    pkg = path / "src" / "pkg"
    if not pkg.is_dir():
        return 0
    return len({item.name for item in pkg.glob("*.py")} & PR_FILES)


class RecordingVerifier:
    """Records how many PRs were present in each worktree the gates ran on."""

    def __init__(self, outcome_for=None) -> None:
        self.seen: list[int] = []
        self.outcome_for = outcome_for

    def verify(self, worktree):
        count = pr_count(worktree)
        self.seen.append(count)
        outcome = Outcome.PASS if self.outcome_for is None else self.outcome_for(count)
        return GateResult(outcome, (), detail=f"saw {count} files")


# -- the policy runs in every attempt on the fresh path ---------------------------------


@pytest.mark.parametrize(
    "policy,expected",
    [
        ("final", [3, 3]),
        ("incremental", [1, 2, 3, 1, 2, 3]),
    ],
)
def test_fresh_verifies_prefixes_and_final_in_every_attempt(
    repo_factory, tmp_path, policy, expected
):
    """Three PRs, two attempts: incremental checks every prefix and final in each attempt."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    spy = RecordingVerifier()
    result = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config_for(policy=policy, attempts=2),
        verifier=spy,
        work_root=tmp_path / "work",
        order=snapshot.canonical_ids,
    )
    assert result.passed
    assert spy.seen == expected


@pytest.mark.parametrize("policy", ["final", "incremental"])
def test_fresh_uses_the_same_policy_as_search_for_one_candidate(
    repo_factory, tmp_path, policy
):
    """A candidate evaluated by the search path and by the fresh path classifies identically."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy=policy, attempts=2)
    order = snapshot.canonical_ids

    # Fails when the second PR is present, so incremental fails a prefix and final fails too.
    def outcome_for(count: int) -> Outcome:
        return Outcome.TEST_FAILURE if count >= 2 else Outcome.PASS

    fresh = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=RecordingVerifier(outcome_for),
        work_root=tmp_path / "fresh-work",
        order=order,
    )
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=RecordingVerifier(outcome_for),
            work_root=tmp_path / "search-work",
        )
        searched = evaluator(order)

    for field in (
        "outcome",
        "failed_prefix",
        "failed_prefix_step",
        "tree_sha",
        "result_sha",
        "merge_states",
    ):
        assert getattr(fresh, field) == getattr(searched, field), field


def test_fresh_verification_bypasses_prefix_merge_shortcuts(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy="final", attempts=1)
    order = snapshot.canonical_ids
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot, config=config, store=store,
            verifier=RecordingVerifier(), work_root=tmp_path / "search-work",
        )
        evaluator(order)
        assert store.count_prefixes() == len(order)

    def forbidden(*args, **kwargs):
        raise AssertionError("fresh verification consulted prefix state")

    monkeypatch.setattr(git_ops, "find_reusable_prefix", forbidden)
    monkeypatch.setattr(Store, "load_prefix", forbidden)
    monkeypatch.setattr(Store, "list_prefixes", forbidden)
    stats = runner.EvaluatorStats()
    result = _fresh_verification(
        repo=repo.path, snapshot=snapshot, config=config, verifier=RecordingVerifier(),
        work_root=tmp_path / "fresh-work", order=order, stats=stats,
    )
    assert result.passed
    assert stats.prefix_reuses == 0
    assert stats.git_merges == len(order)


# -- a failing fresh prefix blocks the export ------------------------------------------


def test_fresh_failing_prefix_is_a_failure_even_when_final_would_pass(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    spy = RecordingVerifier(lambda count: Outcome.TEST_FAILURE if count == 2 else Outcome.PASS)

    result = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config_for(policy="incremental"),
        verifier=spy,
        work_root=tmp_path / "work",
        order=snapshot.canonical_ids,
    )

    assert spy.seen == [1, 2], "the sweep stopped at the failing prefix"
    assert result.passed is False
    assert result.outcome is Outcome.TEST_FAILURE
    assert result.failed_prefix == ("1", "2")
    assert result.failed_prefix_step == 2
    assert result.candidate.ordered_ids == snapshot.canonical_ids


def test_prefix_passing_in_search_but_failing_fresh_blocks_the_export(
    repo_factory, tmp_path, monkeypatch
):
    """Search passes every gate and settles on 3 of 3; the fresh prefix check fails."""
    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification
    fresh_phase = {"active": False}

    def gate(self, worktree):
        count = pr_count(worktree)
        if fresh_phase["active"] and count == 2:
            return GateResult(Outcome.TEST_FAILURE, (), detail="prefix gate failed on recheck")
        return GateResult(Outcome.PASS, (), detail=f"saw {count} files")

    def fresh(**kwargs):
        fresh_phase["active"] = True
        try:
            return original(**kwargs)
        finally:
            fresh_phase["active"] = False

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config_for(policy="incremental"),
        config_path=None,
        output_dir=tmp_path / "out",
    )

    # Search accepted every prefix before the fresh check; the contradiction downgrades the
    # verdict rather than exporting an older claim (RCO-07).
    assert report["search"]["original"]["status"] == str(Status.OPTIMAL)
    assert result.status is Status.UNKNOWN
    assert result.lower_bound == 0
    assert report["selected_prs"] == ["1", "2", "3"]
    rc = report["release_candidate"]
    assert rc["verified"] is False
    assert rc["fresh_verification"] is False
    assert rc["outcome"] == str(Outcome.TEST_FAILURE)
    assert report["exported_ref"] is None
    assert any("fresh re-verification did not pass" in note for note in report["search"]["notes"])
    assert report["verification_result"] == str(Outcome.TEST_FAILURE)


# -- the fresh path bypasses and cannot be replaced by cached evidence ----------------


def test_cached_pass_is_not_substituted_for_fresh_verification(
    repo_factory, tmp_path, monkeypatch
):
    """Second run with a warm cache: search hits the cache, fresh still executes from base."""
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"
    config = config_for(policy="final")
    first, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=output,
    )
    assert first["release_candidate"]["verified"] is True

    verified_paths: list[str] = []
    created: list[tuple[str, str]] = []
    real_verify = runner.Verifier.verify
    real_create = git_ops.create_worktree

    def spy_verify(self, worktree):
        verified_paths.append(worktree.name)
        return real_verify(self, worktree)

    def spy_create(repo_path, base_sha, destination):
        created.append((destination.name, base_sha))
        return real_create(repo_path, base_sha, destination)

    monkeypatch.setattr(runner.Verifier, "verify", spy_verify)
    monkeypatch.setattr(git_ops, "create_worktree", spy_create)

    second, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=output,
    )
    snapshot = git_ops.snapshot_local(repo.path)
    fresh_paths = [name for name in verified_paths if name.startswith("fresh-")]
    assert fresh_paths, "the fresh phase must actually run the gates, not trust cached PASS"
    assert len(fresh_paths) == 1
    assert fresh_paths[0].startswith("fresh-cand-")
    fresh_creations = [entry for entry in created if entry[0].startswith("fresh-")]
    assert fresh_creations
    assert all(sha == snapshot.base_sha for _, sha in fresh_creations), (
        "fresh verification must rebuild the integration from the pinned base"
    )
    assert second["release_candidate"]["fresh_verification"] is True
    assert second["release_candidate"]["verified"] is True
    assert second["accounting"]["cache_hits"] > 0, "the search did use the warm cache"


def test_refresh_does_not_reuse_a_cached_pass_when_the_fresh_check_fails(
    repo_factory, tmp_path, monkeypatch
):
    """A cached PASS in the store cannot stand in for a failing fresh check."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy="final")
    order = snapshot.canonical_ids

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=RecordingVerifier(),
            work_root=tmp_path / "warm",
        )
        warm = evaluator(order)
        assert warm.from_cache is False
        key = evaluator.key_for(order)
        assert store.get_evaluation(key) is not None, "a cached PASS exists in the store"

    class FailingVerifier:
        def verify(self, worktree):
            return GateResult(Outcome.TEST_FAILURE, (), detail="fresh gate fails")

    fresh = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=FailingVerifier(),
        work_root=tmp_path / "fresh",
        order=order,
        expected_tree=warm.tree_sha,
    )
    assert fresh.outcome is Outcome.TEST_FAILURE
    assert fresh.from_cache is False


# -- tree agreement -------------------------------------------------------------------


def test_fresh_tree_differing_from_the_searched_tree_is_unresolved(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    result = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config_for(policy="final"),
        verifier=RecordingVerifier(),
        work_root=tmp_path / "work",
        order=snapshot.canonical_ids,
        expected_tree="0" * 40,
    )
    assert result.outcome is Outcome.UNRESOLVED
    assert "tree" in result.detail
    assert result.tree_sha is not None and result.tree_sha != "0" * 40


def test_tree_mismatch_on_fresh_end_to_end_blocks_export(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification

    def mismatched(**kwargs):
        return original(**{**kwargs, "expected_tree": "0" * 40})

    monkeypatch.setattr(runner, "_fresh_verification", mismatched)
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config_for(policy="final"),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["verified"] is False
    assert rc["outcome"] == str(Outcome.UNRESOLVED)
    assert "tree" in rc["detail"]
    assert report["exported_ref"] is None
    assert result.incumbent is not None, "the search still found a candidate"


def test_the_searched_tree_agrees_with_the_fresh_tree(
    repo_factory, tmp_path
):
    """Healthy run: the integration is deterministic, so the fresh tree equals the searched."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy="final")
    fresh = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=RecordingVerifier(),
        work_root=tmp_path / "fresh",
        order=snapshot.canonical_ids,
    )
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=RecordingVerifier(),
            work_root=tmp_path / "search",
        )
        searched = evaluator(snapshot.canonical_ids)
    assert fresh.tree_sha == searched.tree_sha
    assert fresh.result_sha == searched.result_sha


# -- disagreements across attempts ----------------------------------------------------


def test_fresh_attempts_that_disagree_are_flaky(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    outcomes = iter([Outcome.PASS, Outcome.TEST_FAILURE])
    calls: list[int] = []

    class Alternating:
        def verify(self, worktree):
            calls.append(pr_count(worktree))
            return GateResult(next(outcomes), (), detail="alternating")

    result = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config_for(policy="final", attempts=2),
        verifier=Alternating(),
        work_root=tmp_path / "work",
        order=snapshot.canonical_ids,
    )
    assert calls == [3, 3], "both attempts ran the final gate"
    assert result.outcome is Outcome.FLAKY


def test_flaky_fresh_verification_never_exports(repo_factory, tmp_path, monkeypatch):
    """A fresh phase whose two attempts disagree reports FLAKY and exports nothing."""
    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification
    fresh_phase = {"active": False, "outcomes": iter([Outcome.PASS, Outcome.TEST_FAILURE])}

    def gate(self, worktree):
        if fresh_phase["active"]:
            return GateResult(next(fresh_phase["outcomes"]), (), detail="alternating")
        return GateResult(Outcome.PASS, (), detail="search phase")

    def fresh(**kwargs):
        fresh_phase["active"] = True
        try:
            return original(**kwargs)
        finally:
            fresh_phase["active"] = False

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config_for(policy="final", attempts=2),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["verified"] is False
    assert rc["outcome"] == str(Outcome.FLAKY)
    assert report["exported_ref"] is None


# -- a PASS needs a commit and a tree to be exportable -------------------------------


def test_a_pass_without_a_resolvable_commit_and_tree_is_unresolved(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)

    def fake_integrate(repo_path, worktree, base_sha, order):
        return git_ops.IntegrationResult(
            states=(),
            worktree=worktree,
            head_sha="",
            tree_sha=None,
            status=git_ops.IntegrationStatus.OK,
        )

    monkeypatch.setattr(git_ops, "integrate", fake_integrate)
    result = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config_for(policy="final"),
        verifier=RecordingVerifier(),
        work_root=tmp_path / "work",
        order=snapshot.canonical_ids,
    )
    assert result.outcome is Outcome.UNRESOLVED
    assert "commit" in result.detail and "tree" in result.detail


# -- shared allocator -----------------------------------------------------------------


def test_allocator_gives_every_candidate_and_prefix_a_unique_path(tmp_path):
    allocator = WorktreeAllocator(tmp_path / "work")
    names = [allocator.allocate("cand").name for _ in range(3)]
    names += [allocator.allocate("prefix").name for _ in range(2)]
    assert len(set(names)) == len(names)
    assert all(name.startswith(("cand-", "prefix-")) for name in names)


def test_fresh_and_search_do_not_share_worktree_directories(repo_factory, tmp_path):
    """The fresh path uses its own allocator namespace, so retained worktrees never collide."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy="incremental")
    config.verification.retain_worktree = True
    work_root = tmp_path / "work"
    _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=RecordingVerifier(),
        work_root=work_root,
        order=snapshot.canonical_ids,
    )
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=RecordingVerifier(),
            work_root=work_root,
            keep_worktrees=True,
        )
        evaluator(snapshot.canonical_ids)
    retained = sorted(path.name for path in work_root.iterdir() if path.is_dir())
    assert any(name.startswith("fresh-") for name in retained)
    assert any(name.startswith("cand-") for name in retained)
    assert len(retained) == len(set(retained))


def test_evaluate_candidate_is_the_pipeline_both_paths_use(repo_factory, tmp_path):
    """The search's fresh evaluation and the export gate call the same pipeline function."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(policy="incremental")
    direct = evaluate_candidate(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=RecordingVerifier(),
        allocator=WorktreeAllocator(tmp_path / "direct"),
        order=snapshot.canonical_ids,
    )
    fresh = _fresh_verification(
        repo=repo.path,
        snapshot=snapshot,
        config=config,
        verifier=RecordingVerifier(),
        work_root=tmp_path / "fresh",
        order=snapshot.canonical_ids,
    )
    assert direct.outcome is fresh.outcome is Outcome.PASS
    assert direct.tree_sha == fresh.tree_sha
    assert direct.result_sha == fresh.result_sha
    # The cache wrapper delegates to the same evaluation rather than a second implementation.
    assert CandidateEvaluator._evaluate_fresh.__code__ is not runner._fresh_verification.__code__
    assert "evaluate_candidate" in CandidateEvaluator._evaluate_fresh.__code__.co_names

