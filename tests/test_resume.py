"""Resume continues the recorded search instead of restarting it.

``docs/06-runtime-state.md`` requires checkpoint/resume, and the status doc records the gap:
``resume`` reused evidence but replayed the proposal sequence from the beginning. These tests
pin the behaviour that closes it, in order of strength:

1. a budget-exhausted run persists where it stopped;
2. resuming spends new budget rather than re-walking what it already did;
3. resuming equals one uninterrupted run with the combined budget, which is what makes a
   resumed benchmark rerun reproducible.
"""

from __future__ import annotations

import shutil

import pytest

from rco import runner
from rco.config import RunConfig
from rco.errors import RunError
from rco.models import Status
from rco.runner import run_optimize
from rco.store import Store, run_key
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def config(max_evaluations: int) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {
                "ordering": "canonical",
                "mode": "budgeted",
                "workers": 1,
                "max_evaluations": max_evaluations,
            },
        }
    )


def optimize(repo_path, output_dir, max_evaluations, *, resume=False):
    return run_optimize(
        repo_path=str(repo_path),
        base_ref="main",
        config=config(max_evaluations),
        config_path=None,
        output_dir=output_dir,
        resume=resume,
    )


# -- 1. the checkpoint exists and records where the run stopped ------------------------


def test_budget_exhausted_run_persists_search_progress(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"
    report, result = optimize(repo.path, out, 12)

    # No incumbent yet at 12 evaluations, so the status is UNKNOWN; ``exhausted`` is what says
    # the run stopped for lack of budget rather than by finishing.
    assert result.exhausted is True
    assert result.evaluations >= 12

    key = run_key(report["snapshot"]["digest"], config(12).resume_digest())
    with Store(out / "state.sqlite3") as store:
        progress = store.load_checkpoint(key)

    assert progress is not None, "a budget-exhausted run must persist its search progress"
    assert progress["evaluations_spent"] == result.evaluations
    assert progress["phase"], "the checkpoint must name the phase the run stopped in"
    # The checkpoint records where the search stopped; final verification may subsequently
    # revise the verified lower bound from the ranked shortlist (RCO-07).
    assert progress["lower_bound"] == report["search"]["original"]["lower_bound"]
    assert progress["lower_bound"] <= result.lower_bound == report["search"]["lower_bound"]


def test_finished_run_clears_its_checkpoint(repo_factory, tmp_path):
    """A completed search has nothing to continue, so a stale checkpoint must not linger.

    Two PRs pass the whole-set probe immediately, so this run ends OPTIMAL.
    """
    repo = repo_factory(fixtures.build_all_compatible)
    out = tmp_path / "out"
    report, result = optimize(repo.path, out, 400)
    assert result.status is Status.OPTIMAL

    key = run_key(report["snapshot"]["digest"], config(400).resume_digest())
    with Store(out / "state.sqlite3") as store:
        assert store.load_checkpoint(key) is None


# -- 2. resume spends new budget rather than repeating old work ------------------------


def test_resume_continues_instead_of_restarting(repo_factory, tmp_path):
    """The recorded defect: ``resume`` restarted the proposal sequence from the beginning.

    It behaved as "run again with this budget", so a resume after a 12-evaluation run and a
    resume with 12 more produced 12 more *total*, not 12 more than before.
    """
    repo = repo_factory(fixtures.build_interactions_demo)
    first, first_result = optimize(repo.path, tmp_path / "out", 12)

    # ``max_evaluations`` is the size of the whole search, so resuming asks for more total.
    second, second_result = optimize(repo.path, tmp_path / "out", 24, resume=True)

    total_first = first_result.evaluations
    # The resumed run reports the whole search, so its count carries the earlier work forward.
    assert second_result.evaluations > total_first, (
        "resume re-walked the same proposals: the resumed run spent no new budget"
    )
    assert second["resume"]["resumed_from"] == total_first
    assert second["search"]["notes"]


# -- 3. resume is equivalent to one uninterrupted run ---------------------------------


def test_resume_matches_one_run_with_the_combined_budget(repo_factory, tmp_path):
    """Determinism: 12 then 12 must equal a single run of 24.

    Without this, a resumed benchmark rerun answers a different question from the original,
    and its measured numbers cannot be compared.
    """
    repo = repo_factory(fixtures.build_interactions_demo)

    split_first, _ = optimize(repo.path, tmp_path / "split", 12)
    split_report, split_result = optimize(repo.path, tmp_path / "split", 24, resume=True)

    whole_report, whole_result = optimize(repo.path, tmp_path / "whole", 24)

    assert split_result.selected == whole_result.selected
    assert split_result.status is whole_result.status
    assert split_result.upper_bound == whole_result.upper_bound
    assert split_result.evaluations == whole_result.evaluations
    assert split_report["selected_prs"] == whole_report["selected_prs"]
    assert split_first["snapshot"]["digest"] == whole_report["snapshot"]["digest"]


@pytest.mark.parametrize("first_budget", [4, 8, 12, 20])
def test_split_at_several_points_matches_the_whole_run(repo_factory, tmp_path, first_budget):
    """The equivalence must hold wherever the interruption falls, not at one lucky split."""
    repo = repo_factory(fixtures.build_interactions_demo)
    total = 24

    optimize(repo.path, tmp_path / "split", first_budget)
    _, split_result = optimize(repo.path, tmp_path / "split", total, resume=True)
    _, whole_result = optimize(repo.path, tmp_path / "whole", total)

    assert split_result.selected == whole_result.selected
    assert split_result.status is whole_result.status
    assert split_result.evaluations == whole_result.evaluations


# -- 4. progress belongs to one configuration ------------------------------------------


def test_changed_ordering_does_not_resume_another_runs_progress(repo_factory, tmp_path):
    """A checkpoint answers the question its configuration asked.

    Swapping the ordering policy changes which candidates the search would try, so continuing
    the old observation list under the new policy would replay steps the new run would never
    have taken. Resume must fall back to a fresh search instead.
    """
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"

    optimize(repo.path, out, 12)

    def other_order(path):
        return run_optimize(
            repo_path=str(path),
            base_ref="main",
            config=RunConfig.model_validate(
                {
                    "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
                    "optimization": {
                        "ordering": "permutation",
                        "mode": "budgeted",
                        "workers": 1,
                        "max_evaluations": 24,
                    },
                }
            ),
            config_path=None,
            output_dir=out,
            resume=True,
        )

    report, result = other_order(repo.path)

    assert report["resume"]["resumed"] is False
    assert report["resume"]["resumed_from"] == 0
    assert result.replayed == 0


def test_resume_after_a_finished_run_starts_over(repo_factory, tmp_path):
    """Nothing was left to continue, so ``resume`` behaves like a fresh run of the same size."""
    repo = repo_factory(fixtures.build_all_compatible)
    out = tmp_path / "out"

    optimize(repo.path, out, 400)
    report, result = optimize(repo.path, out, 400, resume=True)

    assert report["resume"]["resumed"] is False
    assert result.replayed == 0


# -- 5. the report separates work carried forward from work done now --------------------


def test_resume_report_separates_replayed_from_executed(repo_factory, tmp_path):
    """A benchmark rerun must be able to tell how much of its cost was re-walking."""
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"

    _, first_result = optimize(repo.path, out, 12)
    report, result = optimize(repo.path, out, 24, resume=True)

    resume = report["resume"]
    assert resume["resumed"] is True
    assert resume["replayed"] == first_result.evaluations
    assert resume["executed"] == result.evaluations - resume["replayed"]
    assert resume["executed"] > 0
    assert result.replayed == resume["replayed"]


# -- 6. documented limits --------------------------------------------------------------


def test_exact_mode_writes_no_checkpoint(repo_factory, tmp_path):
    """Exact mode takes no ``progress``: a resumed exact run would be a restart.

    Recorded as a limit in ``docs/15-checkpointed-resume.md``. Pinned here so the doc cannot
    quietly become false.
    """
    repo = repo_factory(fixtures.build_all_compatible)
    out = tmp_path / "out"

    exact = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {
                "ordering": "canonical",
                "mode": "exact",
                "workers": 1,
                "max_evaluations": 2,
            },
        }
    )
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=exact,
        config_path=None,
        output_dir=out,
    )

    assert result.status is Status.OPTIMAL
    key = run_key(report["snapshot"]["digest"], exact.resume_digest())
    with Store(out / "state.sqlite3") as store:
        assert store.load_checkpoint(key) is None


def test_wall_clock_stop_keeps_checkpoint_with_stop_reason(repo_factory, tmp_path):
    """A deadline stop is resumable and names its stop reason explicitly."""
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"

    timed = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {
                "ordering": "canonical",
                "mode": "budgeted",
                "workers": 1,
                "max_evaluations": 400,
                "wall_clock_seconds": 1,
            },
        }
    )
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=timed,
        config_path=None,
        output_dir=out,
    )

    assert result.exhausted is False
    assert result.stop_reason == "deadline"
    key = run_key(report["snapshot"]["digest"], timed.resume_digest())
    with Store(out / "state.sqlite3") as store:
        progress = store.load_checkpoint(key)
    assert progress is not None and progress["stop_reason"] == "deadline"


def test_crash_persists_journal_and_resume_retries_pending(repo_factory, tmp_path, monkeypatch):
    """A crash leaves committed entries durable; the pending one is retried, not replayed."""
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"
    original = runner.CandidateEvaluator.__call__
    calls = []

    def crash(self, order):
        calls.append(order)
        if len(calls) == 5:
            raise OSError("simulated crash")
        return original(self, order)

    monkeypatch.setattr(runner.CandidateEvaluator, "__call__", crash)
    with pytest.raises(OSError, match="simulated crash"):
        optimize(repo.path, out, 12)
    monkeypatch.setattr(runner.CandidateEvaluator, "__call__", original)

    with Store(out / "state.sqlite3") as store:
        crashed = store.find_checkpoint(config(12).resume_digest())
    assert crashed["stop_reason"] == "interrupted"
    assert crashed["frontier"]["pending"] is True
    assert [e["status"] for e in crashed["journal"]] == ["committed"] * 4 + ["pending"]

    report, _ = optimize(repo.path, out, 12, resume=True)
    assert report["resume"]["resumed"] is True
    assert report["resume"]["replayed"] == 4


def test_resume_rejects_env_mismatch_and_missing_snapshot(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"
    first, _ = optimize(repo.path, out, 4)
    digest = first["snapshot"]["digest"]
    key = run_key(digest, config(4).resume_digest())
    with Store(out / "state.sqlite3") as store:
        payload = store.load_checkpoint(key)
        payload["environment_digest"] = "other"
        store.save_checkpoint(key, digest, config(4).resume_digest(), "p", payload)
    with pytest.raises(RunError, match="environment identity changed"):
        optimize(repo.path, out, 8, resume=True)
    shutil.rmtree(repo.path)
    with pytest.raises(RunError, match="pinned snapshot"):
        optimize(repo.path, out, 8, resume=True)
