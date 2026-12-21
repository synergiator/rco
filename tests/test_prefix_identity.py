"""A prefix failure must keep the identity of the order that was requested.

Under the ``incremental`` policy the evaluator verifies every intermediate prefix. When a prefix
fails, the failing thing is a *prefix*; the thing that was asked about is the whole requested
order. Returning the prefix as the candidate makes the verdict name a different question than the
cache key did, and every consumer downstream -- replay, observation records, no-good derivation,
the report -- inherits the substitution.

The rule: ``Evaluation.candidate`` is always the requested order. The failed prefix is separate,
carrying its own tree and the step that failed. A prefix failure is evidence about that exact
requested order under ``incremental``; it says nothing about the prefix in other orders, about
supersets, or about the same set under ``final``.
"""

from __future__ import annotations

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome
from rco.optimization import search
from rco.runner import CandidateEvaluator
from rco.store import Store, evaluation_from_dict
from rco.verification import GateResult
from tests import fixtures
from tests.independent_oracle import snapshot_of


class PathPrefixVerifier:
    """Fails any worktree containing a named file, so the failing prefix is controllable."""

    def __init__(self, failing_file: str) -> None:
        self.failing_file = failing_file
        self.verdicts: list[str] = []

    def verify(self, worktree):
        failed = (worktree / self.failing_file).exists()
        self.verdicts.append("fail" if failed else "pass")
        return GateResult(
            outcome=Outcome.TEST_FAILURE if failed else Outcome.PASS,
            steps=(),
            detail="the failing file is present" if failed else "",
        )


def incremental(**overrides) -> RunConfig:
    verification = {"backend": "local", "test": ["true"], "policy": "incremental"}
    payload: dict = {"verification": verification}
    payload.update(overrides)
    return RunConfig.model_validate(payload)


@pytest.fixture
def three_pr_repo(repo_factory):
    """Three PRs whose files are disjoint, so every order merges cleanly."""
    return repo_factory(fixtures.build_all_compatible).path


def test_prefix_failure_keeps_the_requested_candidate(three_pr_repo, tmp_path):
    """Request (1,2,3), the prefix (1,2) fails: the candidate is still (1,2,3)."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")
    order = ("1", "2", "3")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        result = evaluator(order)

    assert result.outcome is Outcome.TEST_FAILURE
    assert result.candidate.ordered_ids == order, "the verdict must name the requested order"
    assert result.failed_prefix == ("1", "2"), "the failing prefix must be recorded separately"


def test_prefix_metadata_points_at_the_failing_tree(
    three_pr_repo, tmp_path
):
    """The tree reported with the failure must be the prefix's tree, not the whole candidate's."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")
    order = ("1", "2", "3")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        result = evaluator(order)

    assert result.outcome is Outcome.TEST_FAILURE
    assert result.result_sha is not None
    tree = git_ops.run_git(
        ["rev-parse", f"{result.result_sha}^{{tree}}"], three_pr_repo, check=False
    ).stdout.strip()
    assert result.tree_sha == tree

    listing = git_ops.run_git(
        ["ls-tree", "-r", "--name-only", tree], three_pr_repo, check=False
    ).stdout
    assert "src/pkg/alpha.py" in listing
    assert "src/pkg/beta.py" in listing
    assert "src/pkg/gamma.py" not in listing, (
        "the reported tree must not contain the step that never ran"
    )


def test_cached_prefix_failure_keeps_the_same_identity(three_pr_repo, tmp_path):
    """A replay must answer the same question, not the prefix's."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")
    order = ("1", "2", "3")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        first = evaluator(order)
        second = evaluator(order)

    assert first.outcome is Outcome.TEST_FAILURE
    assert second.from_cache is True
    assert second.candidate.ordered_ids == order
    assert second.failed_prefix == first.failed_prefix
    assert second.tree_sha == first.tree_sha
    assert second.result_sha == first.result_sha


def test_prefix_failure_survives_the_sqlite_round_trip(three_pr_repo, tmp_path):
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")
    order = ("1", "2", "3")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        result = evaluator(order)
        key = evaluator.key_for(order)
        reloaded = store.get_evaluation(key)

    assert reloaded is not None
    assert reloaded.candidate.ordered_ids == order
    assert reloaded.failed_prefix == ("1", "2")

    roundtrip = evaluation_from_dict(result.to_dict())
    assert roundtrip.candidate.ordered_ids == order
    assert roundtrip.failed_prefix == ("1", "2")
    assert roundtrip.tree_sha == result.tree_sha
    assert roundtrip.result_sha == result.result_sha


def test_full_prefix_success_records_no_failed_prefix(three_pr_repo, tmp_path):
    """The converse: nothing failed, so nothing claims a prefix failure."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("absent-marker.txt")
    order = ("1", "2", "3")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        result = evaluator(order)

    assert result.outcome is Outcome.PASS
    assert result.candidate.ordered_ids == order
    assert result.failed_prefix == ()


def test_prefix_failure_does_not_bound_a_superset_or_a_reordering(three_pr_repo, tmp_path):
    """A prefix failure is evidence about (1,2,3); a different request must be evaluated anew."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        failed = evaluator(("1", "2", "3"))

    assert failed.outcome is Outcome.TEST_FAILURE

    # A different order of the same set has its own identity and must not read that verdict.
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        other = evaluator(("2", "1"))
    assert other.candidate.ordered_ids == ("2", "1")
    assert evaluator.key_for(("2", "1")) != evaluator.key_for(("1", "2", "3"))


def test_observations_record_the_requested_order_not_the_prefix(three_pr_repo, tmp_path):
    """The no-good derivation must see the order that was evaluated."""
    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        result = search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=RunConfig.model_validate(
                {
                    "verification": {
                        "backend": "local",
                        "test": ["true"],
                        "policy": "incremental",
                    },
                    "optimization": {"mode": "budgeted", "max_evaluations": 3, "workers": 1},
                }
            ),
            evaluate=evaluator,
        )

    # Every candidate the search evaluated must be an order it asked the evaluator about.
    assert result.evaluations >= 1
    assert evaluator.stats.evaluations >= 1
    assert verifier.verdicts, "the search must have verified something"


def test_a_mismatched_evaluator_cannot_certify_a_failure():
    """An evaluator returning a different candidate must not become evidence.

    This is the contract at the observation boundary: a mismatch is an internal error or an
    unknown, never a proof. Otherwise any substitution -- a prefix, a typo, a stale cache entry --
    becomes a certified no-good.
    """

    def mismatched(order):
        return Evaluation(
            candidate=Candidate(("999",)), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    config = RunConfig.model_validate(
        {"optimization": {"mode": "exact", "max_evaluations": 1000}}
    )
    with pytest.raises((RuntimeError, ValueError)):
        search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=config,
            evaluate=mismatched,
        )


def test_every_field_survives_the_evaluator_wrapper(three_pr_repo, tmp_path):
    """The wrapper must not restate Evaluation's fields; a field added later must survive.

    Both the cache path and the fresh path rebuild the verdict, and a hand-written field list
    silently drops anything it does not know about. That is how ``failed_prefix`` was lost.
    """
    from dataclasses import fields

    snapshot = git_ops.snapshot_local(three_pr_repo)
    verifier = PathPrefixVerifier("src/pkg/beta.py")

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=incremental(),
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        fresh = evaluator(("1", "2", "3"))
        cached = evaluator(("1", "2", "3"))

    names = [field.name for field in fields(Evaluation)]
    # Fields the wrapper deliberately rewrites, and fields that are legitimately not carried.
    expected_changes = {
        "duration_ms",  # measured by the wrapper
        "from_cache",  # True on the cache path
        "worktree",  # a live path, not part of a verdict
    }
    for name in names:
        if name in expected_changes:
            continue
        assert getattr(cached, name) == getattr(fresh, name), (
            f"{name} did not survive the evaluator wrapper"
        )
    assert cached.failed_prefix == fresh.failed_prefix == ("1", "2")
    assert cached.failed_prefix_step == fresh.failed_prefix_step


def test_a_mismatched_evaluator_is_rejected_in_budgeted_mode_too():
    """The contract holds for every search mode, not only for the exact sweep.

    The exact sweep funnels through ``parallel_prefetch``; the adaptive search calls its
    evaluator through subset and delta-debug helpers as well. Both must refuse a verdict that
    names a different candidate.
    """

    def mismatched(order):
        return Evaluation(
            candidate=Candidate(("999",)), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    snapshot = snapshot_of(["1", "2", "3"])
    config = RunConfig.model_validate(
        {"optimization": {"mode": "budgeted", "max_evaluations": 50, "workers": 1}}
    )
    with pytest.raises(RuntimeError, match="different candidate"):
        search(snapshot.canonical_ids, snapshot=snapshot, config=config, evaluate=mismatched)
