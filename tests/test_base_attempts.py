"""Base verification honours the same attempt aggregation as candidate evaluation.

The defect this pins: ``verify_base`` called ``verifier.verify`` once and ignored
``verification.attempts``. A base that passes on one run and fails on the next would start an
optimisation from evidence that did not reproduce, while the same nondeterminism on a candidate
was classified ``FLAKY``. Base and candidates are the same question -- does this tree pass the
declared gates every time? -- so they now go through the same ``evaluate_candidate`` pipeline
with the empty order, and a base must pass every declared attempt before search starts.

A failing base still blocks optimisation; repair mode is not implemented.
"""

from __future__ import annotations

import pytest

from rco import git_ops, runner
from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import run_optimize, verify_base
from rco.verification import GateResult
from tests import fixtures


def config(*, attempts: int = 1, **verification) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["true"],
                "attempts": attempts,
                **verification,
            },
            "optimization": {"mode": "exact", "workers": 1, "max_evaluations": 100},
        }
    )


class SequencedVerifier:
    """Returns the scripted outcomes in order and records each worktree it saw."""

    def __init__(self, outcomes: list[Outcome]) -> None:
        self.remaining = iter(outcomes)
        self.seen: list = []

    def verify(self, worktree):
        self.seen.append(worktree)
        return GateResult(next(self.remaining), (), detail="scripted")


# -- the base must pass every declared attempt -----------------------------------------


@pytest.mark.parametrize(
    "outcomes,expected",
    [
        ([Outcome.PASS, Outcome.PASS, Outcome.PASS], Outcome.PASS),
        ([Outcome.PASS, Outcome.TEST_FAILURE, Outcome.PASS], Outcome.FLAKY),
        ([Outcome.TIMEOUT, Outcome.TIMEOUT, Outcome.TIMEOUT], Outcome.TIMEOUT),
        ([Outcome.TEST_FAILURE, Outcome.TEST_FAILURE, Outcome.TEST_FAILURE], Outcome.TEST_FAILURE),
        ([Outcome.PASS], Outcome.PASS),
    ],
)
def test_base_outcomes_follow_the_attempt_policy(repo_factory, tmp_path, outcomes, expected):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    verifier = SequencedVerifier(outcomes)
    work = tmp_path / "work"
    work.mkdir()

    result = verify_base(
        repo=repo.path,
        snapshot=snapshot,
        config=config(attempts=len(outcomes)),
        verifier=verifier,
        work_root=work,
    )

    assert result.outcome is expected
    assert len(verifier.seen) == len(outcomes), "every declared attempt runs"
    assert result.attempt_outcomes == tuple(str(item) for item in outcomes)
    assert result.attempt == len(outcomes)
    assert result.result_sha == snapshot.base_sha
    assert result.worktree is None


def test_each_base_attempt_gets_a_fresh_worktree_and_leaves_none_behind(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    verifier = SequencedVerifier([Outcome.PASS, Outcome.PASS, Outcome.PASS])
    work = tmp_path / "work"
    work.mkdir()

    verify_base(
        repo=repo.path,
        snapshot=snapshot,
        config=config(attempts=3),
        verifier=verifier,
        work_root=work,
    )

    paths = [str(path) for path in verifier.seen]
    assert len(set(paths)) == 3, "each attempt gets its own disposable worktree"
    assert all(not path.exists() for path in verifier.seen)
    assert list(work.iterdir()) == [], "no base worktrees linger after the attempts"
    # Each attempt was checked out at the pinned base commit, with its own allocator path.
    for path in verifier.seen:
        assert path.name.startswith("base-cand-")


def test_a_base_attempt_that_dirties_its_tree_does_not_affect_the_next(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)

    class DirtyingVerifier:
        def __init__(self) -> None:
            self.seen: list = []

        def verify(self, worktree):
            assert not (worktree / "dirty-marker").exists(), (
                "a previous attempt's writes must not leak into the next attempt"
            )
            (worktree / "dirty-marker").write_text("dirty")
            self.seen.append(worktree)
            return GateResult(Outcome.PASS, ())

    verifier = DirtyingVerifier()
    work = tmp_path / "work"
    work.mkdir()
    result = verify_base(
        repo=repo.path,
        snapshot=snapshot,
        config=config(attempts=3),
        verifier=verifier,
        work_root=work,
    )
    assert result.outcome is Outcome.PASS
    assert len(verifier.seen) == 3
    assert all(not path.exists() for path in verifier.seen)
    assert list(work.iterdir()) == []


# -- a non-passing base blocks search and export ---------------------------------------


def test_a_flaky_base_prevents_search_and_export(repo_factory, tmp_path, monkeypatch):
    """PASS, TEST_FAILURE, PASS: FLAKY, search never invoked, nothing exported."""
    repo = repo_factory(fixtures.build_all_compatible)
    responses = iter([Outcome.PASS, Outcome.TEST_FAILURE, Outcome.PASS])
    seen: list = []

    def gate(self, path):
        seen.append(path)
        return GateResult(next(responses), ())

    def forbidden(*args, **kwargs):
        pytest.fail("search started despite inconsistent base evidence")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "search", forbidden)

    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(attempts=3),
        config_path=None,
        output_dir=tmp_path / "out",
    )

    assert len(seen) == 3, "all three base attempts ran before deciding"
    base = report["base_verification"]
    assert base["outcome"] == str(Outcome.FLAKY)
    assert base["attempts"] == 3
    assert base["attempt_outcomes"] == ["PASS", "TEST_FAILURE", "PASS"]
    assert report["exported_ref"] is None
    assert report["release_candidate"] is None
    assert report["selected_count"] == 0
    assert result.status is not None


@pytest.mark.parametrize(
    "scripted",
    [
        [Outcome.TIMEOUT, Outcome.TIMEOUT, Outcome.TIMEOUT],
        [Outcome.TEST_FAILURE, Outcome.TEST_FAILURE, Outcome.TEST_FAILURE],
        [Outcome.BUILD_FAILURE, Outcome.BUILD_FAILURE, Outcome.BUILD_FAILURE],
    ],
)
def test_a_failing_base_never_starts_search(repo_factory, tmp_path, monkeypatch, scripted):
    repo = repo_factory(fixtures.build_all_compatible)
    responses = iter(scripted)

    def gate(self, path):
        return GateResult(next(responses), ())

    def forbidden(*args, **kwargs):
        pytest.fail("search started from a failing base")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "search", forbidden)

    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(attempts=3),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    base = report["base_verification"]
    assert base["outcome"] == str(scripted[0])
    assert base["attempt_outcomes"] == [str(item) for item in scripted]
    assert report["release_candidate"] is None
    assert report["exported_ref"] is None


def test_a_passing_base_runs_every_attempt_and_searches_once(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    base_calls: list = []
    search_calls = {"count": 0}
    real_verify = runner.Verifier.verify
    real_search = runner.search

    def gate(self, path):
        name = str(path)
        if "base-cand-" in name:
            base_calls.append(name)
        return real_verify(self, path)

    def spy_search(*args, **kwargs):
        search_calls["count"] += 1
        return real_search(*args, **kwargs)

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "search", spy_search)

    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(attempts=3),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert len(base_calls) == 3, "the base ran all three attempts"
    assert search_calls["count"] == 1, "search ran once"
    base = report["base_verification"]
    assert base["outcome"] == str(Outcome.PASS)
    assert base["attempt_outcomes"] == ["PASS", "PASS", "PASS"]
    assert base["attempts"] == 3
    assert report["release_candidate"]["verified"] is True


# -- attempts=1 keeps the single-run contract -----------------------------------------


def test_single_attempt_base_runs_once_and_reports_its_outcome(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(fixtures.build_all_compatible)
    base_calls: list = []
    real_verify = runner.Verifier.verify

    def gate(self, path):
        if "base-cand-" in str(path):
            base_calls.append(str(path))
        return real_verify(self, path)

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(attempts=1),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert len(base_calls) == 1
    base = report["base_verification"]
    assert base["outcome"] == str(Outcome.PASS)
    assert base["attempts"] == 1
    assert base["attempt_outcomes"] == ["PASS"]


# -- the per-attempt record survives the cache and report -------------------------------


def test_attempt_outcomes_round_trip_through_serialisation(repo_factory, tmp_path):
    from rco.models import Candidate, Evaluation
    from rco.store import evaluation_from_dict

    evaluation = Evaluation(
        candidate=Candidate(("1", "2")),
        outcome=Outcome.FLAKY,
        duration_ms=5,
        attempt=3,
        attempt_outcomes=("PASS", "TEST_FAILURE", "PASS"),
        detail="inconsistent outcomes",
    )
    payload = evaluation.to_dict()
    assert payload["attempt_outcomes"] == ["PASS", "TEST_FAILURE", "PASS"]
    reloaded = evaluation_from_dict(payload)
    assert reloaded.attempt_outcomes == ("PASS", "TEST_FAILURE", "PASS")
    assert reloaded.outcome is Outcome.FLAKY
    assert reloaded.attempt == 3


def test_an_old_record_without_attempt_outcomes_claims_none():
    """Records written before the field existed made no per-attempt claim."""
    from rco.store import evaluation_from_dict

    old = {
        "candidate": {"ordered_ids": ["1"]},
        "outcome": "PASS",
        "duration_ms": 0,
    }
    reloaded = evaluation_from_dict(old)
    assert reloaded.attempt_outcomes == ()


def test_flaky_candidate_also_records_attempt_outcomes(repo_factory, tmp_path, monkeypatch):
    """The candidate path and the base path record per-attempt outcomes the same way."""
    from rco.runner import CandidateEvaluator
    from rco.store import Store

    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    outcomes = iter([Outcome.PASS, Outcome.TEST_FAILURE])

    class Alternating:
        def verify(self, worktree):
            return GateResult(next(outcomes), ())

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config(attempts=2),
            store=store,
            verifier=Alternating(),
            work_root=tmp_path / "work",
        )
        result = evaluator(snapshot.canonical_ids[:1])
    assert result.outcome is Outcome.FLAKY
    assert result.attempt_outcomes == ("PASS", "TEST_FAILURE")
