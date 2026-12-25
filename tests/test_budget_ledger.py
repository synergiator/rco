"""The evaluation budget is a single ledger: every path reserves before it submits.

The defect this pins: budgeted search counted evaluations per algorithm with hand-written
``result.evaluations += 1`` lines and only checked the budget at some outer loop heads.
``greedy_prefix_search`` took no budget argument at all, so budget 12 spent 14; delta debugging
and a permutation order list could overshoot the same way; exact mode ignored the budget and the
deadline completely; and submitting a batch larger than the remaining budget evaluated all of it.

The ledger reserves one *logical* evaluation for every attempted ordered candidate -- cache hits
and checkpoint replays included, because they are steps the search took -- before the evaluator
is called. It also keeps the quantities that were conflated: physical executions, cache hits,
replays. Unvisited candidates are never recorded as failures.
"""

from __future__ import annotations

import pytest

from rco.config import RunConfig
from rco.models import Evaluation, Outcome, Status
from rco.optimization import (
    BudgetLedger,
    Relations,
    SearchProgress,
    adaptive_search,
    delta_debug,
    exhaustive_search,
    greedy_prefix_search,
    search,
)
from tests.independent_oracle import Oracle, assert_sound, snapshot_of

#: Outcomes that are not evidence of infeasibility.
INCONCLUSIVE = [
    Outcome.TIMEOUT,
    Outcome.INFRASTRUCTURE_FAILURE,
    Outcome.FLAKY,
    Outcome.UNRESOLVED,
]


def budgeted(budget: int, *, mode: str = "budgeted", **optimization) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {
                "ordering": "canonical",
                "workers": 1,
                "max_evaluations": budget,
                "mode": mode,
                **optimization,
            },
        }
    )


def exact(budget: int, **optimization) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {
                "mode": "exact",
                "ordering": "canonical",
                "max_evaluations": budget,
                **optimization,
            },
        }
    )


# -- the ledger itself ------------------------------------------------------------------


def test_ledger_reserves_before_submitting_and_refuses_when_empty():
    ledger = BudgetLedger(limit=2)
    calls: list[tuple[str, ...]] = []

    def evaluate(order):
        from rco.models import Candidate

        calls.append(order)
        return Evaluation(candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0)

    assert ledger.submit(evaluate, ("1",)) is not None
    assert ledger.submit(evaluate, ("2",)) is not None
    assert ledger.submit(evaluate, ("3",)) is None
    assert calls == [("1",), ("2",)], "a refused reservation must not reach the evaluator"
    assert ledger.logical == 2
    assert ledger.remaining() == 0
    assert ledger.exhausted() is True


def test_ledger_truncates_a_batch_to_the_remaining_budget():
    ledger = BudgetLedger(limit=3)
    ledger.logical = 1
    assert ledger.reserve_batch(10) == 2
    assert ledger.reserve_batch(10) == 0
    assert ledger.logical == 3


def test_ledger_separates_logical_physical_cache_and_replay_counts():
    from rco.models import Candidate

    ledger = BudgetLedger(limit=10)

    def outcome(*, from_cache=False):
        return Evaluation(
            candidate=Candidate(("1",)),
            outcome=Outcome.TEST_FAILURE,
            duration_ms=0,
            from_cache=from_cache,
        )

    ledger.logical += 1
    ledger.record(outcome())  # physical
    ledger.logical += 1
    ledger.record(outcome(from_cache=True))  # cache hit
    ledger.logical += 1
    ledger.mark_replayed()
    ledger.record(outcome(from_cache=True))  # replay wins over the recorded cache flag
    assert (ledger.logical, ledger.physical, ledger.cache_hits, ledger.replays) == (3, 1, 1, 1)


# -- budgets 1, 2, 3, 7 across every path -----------------------------------------------


@pytest.mark.parametrize("budget", [1, 2, 3, 7])
@pytest.mark.parametrize("ordering", ["canonical", "permutation"])
@pytest.mark.parametrize("mode", ["exact", "budgeted"])
def test_no_path_exceeds_the_budget(budget, ordering, mode):
    """Every oracle invocation is a logical reservation; none can exceed the limit."""
    snapshot = snapshot_of(["1", "2", "3", "4", "5"])
    oracle = Oracle([("1",)], default=Outcome.TEST_FAILURE)
    config = RunConfig.model_validate(
        {
            "optimization": {
                "mode": mode,
                "ordering": ordering,
                "workers": 1,
                "max_evaluations": budget,
                "solver": {"enabled": True},
            }
        }
    )
    result = search(snapshot.canonical_ids, snapshot=snapshot, config=config, evaluate=oracle)
    assert len(oracle.calls) == result.physical_evaluations <= budget
    assert result.evaluations == len(oracle.calls) <= budget
    assert_sound(result, oracle.passing)


@pytest.mark.parametrize("budget", [1, 2, 3, 7])
def test_greedy_stops_at_the_budget_and_keeps_what_it_verified(budget):
    """A greedy step started with two units left spends at most two, not a whole order."""
    snapshot = snapshot_of(["1", "2", "3", "4", "5", "6"])
    oracle = Oracle([tuple(str(item) for item in range(1, k + 1)) for k in range(1, 7)])
    result = greedy_prefix_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        order=snapshot.canonical_ids,
        config=budgeted(budget),
        evaluate=oracle,
        relations=Relations(),
        ledger=BudgetLedger(limit=budget),
    )
    assert len(oracle.calls) <= budget
    assert result.evaluations <= budget
    assert result.lower_bound == len(result.selected) == min(budget, 6)
    if result.incumbent is not None:
        assert result.incumbent.candidate.ordered_ids in oracle.passing


@pytest.mark.parametrize("budget", [1, 2, 3, 7])
def test_delta_debug_stops_at_the_budget(budget):
    snapshot = snapshot_of(["1", "2", "3", "4", "5", "6"])
    oracle = Oracle([], default=Outcome.TEST_FAILURE)
    from rco.optimization import SearchResult

    result = SearchResult(status=Status.UNKNOWN, upper_bound=6)
    minimised = delta_debug(
        snapshot.canonical_ids,
        evaluate=oracle,
        snapshot=snapshot,
        config=budgeted(budget),
        result=result,
        max_probes=24,
        ledger=BudgetLedger(limit=budget, sink=result),
    )
    assert len(oracle.calls) <= budget
    assert result.evaluations <= budget
    # A smaller failing set is only adopted when its probe conclusively failed.
    assert frozenset(minimised) <= frozenset(snapshot.canonical_ids)


@pytest.mark.parametrize("budget", [1, 2, 3, 7])
def test_repair_and_random_stages_respect_the_budget(budget):
    """The later stages (random subsets, repair-by-inclusion) submit only what is left."""
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = snapshot_of(ids)
    passing = [tuple(ids[:k]) for k in range(1, 6)] + [("1", "6")]
    oracle = Oracle(passing)
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(budget, seed=108),
        evaluate=oracle,
        relations=Relations(),
    )
    assert len(oracle.calls) == result.physical_evaluations <= budget
    assert result.evaluations <= budget


# -- deadline ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["exact", "budgeted"])
def test_a_deadline_crossing_inside_a_nested_loop_stops_submissions(mode):
    snapshot = snapshot_of(["1", "2", "3", "4", "5"])
    oracle = Oracle(default=Outcome.TIMEOUT)
    result = search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(100, mode=mode, ordering="permutation"),
        evaluate=oracle,
        deadline=lambda: len(oracle.calls) >= 2,
    )
    assert len(oracle.calls) == 2, "no submission after the deadline fired"
    assert result.status is not Status.OPTIMAL
    assert result.upper_bound == 5
    assert result.deadline_reached is True
    assert result.exhausted is False, "a deadline stop is not a budget exhaustion"


# -- batches ----------------------------------------------------------------------------


def test_a_batch_larger_than_the_remaining_budget_submits_only_the_slots_left():
    """One level with more candidates than the budget: only the granted slots are submitted."""
    snapshot = snapshot_of(["1", "2", "3", "4", "5", "6"])
    oracle = Oracle()
    submitted: list[list[tuple[str, ...]]] = []

    def batch(orders):
        submitted.append(list(orders))
        return [oracle(order) for order in orders]

    # Budget 3: the single size-6 candidate is evaluated directly (one slot) and fails; the
    # size-5 level has six candidates but only two slots remain, so the batch carries exactly
    # those two and the level is marked open rather than failed.
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(3),
        evaluate=oracle,
        relations=Relations(),
        batch=batch,
    )
    assert len(oracle.calls) == 3
    assert [len(item) for item in submitted] == [2]
    assert result.evaluations == result.physical_evaluations == 3
    assert result.exhausted is True
    assert result.upper_bound == 6


def test_exact_level_is_submitted_in_capped_batches_not_whole():
    snapshot = snapshot_of(["1", "2", "3", "4", "5", "6"])
    serial_oracle = Oracle()
    serial = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(100, workers=2),
        evaluate=serial_oracle,
        relations=Relations(),
    )
    oracle = Oracle()
    submitted: list[list[tuple[str, ...]]] = []

    def batch(orders):
        submitted.append(list(orders))
        return [oracle(order) for order in orders]

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(100, workers=2),
        evaluate=oracle,
        relations=Relations(),
        batch=batch,
    )

    assert result.status is serial.status
    assert result.evaluations == serial.evaluations == len(oracle.calls)
    assert result.lower_bound == serial.lower_bound
    assert result.upper_bound == serial.upper_bound
    assert len(submitted) > 1
    assert all(len(item) <= 2 for item in submitted)
    assert any(len(item) == 2 for item in submitted)


# -- interruption is not failure --------------------------------------------------------


@pytest.mark.parametrize("budget", [1, 2])
def test_exact_mode_honours_the_budget_and_never_claims_false_optimality(budget):
    """Exact mode used to ignore the budget. It now stops and reports a partial bound."""
    ids = ["1", "2", "3", "4", "5"]
    snapshot = snapshot_of(ids)
    # The only passing candidate is at size 3; a budget of 1 or 2 cannot reach it.
    passing = [("1", "2", "3")]
    oracle = Oracle(passing)

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(budget),
        evaluate=oracle,
        relations=Relations(),
    )

    assert len(oracle.calls) <= budget
    assert result.status is not Status.OPTIMAL
    assert result.status is not Status.INFEASIBLE
    assert result.upper_bound == len(ids), "unvisited levels stay open"
    assert result.exhausted is True
    assert_sound(result, oracle.passing)


def test_exact_mode_interrupted_at_a_larger_level_does_not_report_a_smaller_optimum():
    """The level above the pass was left open, so the pass is FEASIBLE with that bound."""
    ids = ["1", "2", "3", "4", "5"]
    snapshot = snapshot_of(ids)
    # The top level is inconclusive, so it stays open; the size-4 order passes. Budget 2 stops
    # the sweep inside the size-4 level after that pass, and the open size-5 level remains the
    # bound: 4 is verified but not optimal.
    oracle = Oracle([("1", "2", "3", "4")], unknown={tuple(ids): Outcome.TIMEOUT})

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(2),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.FEASIBLE
    assert result.lower_bound == 4
    assert result.upper_bound == 5
    assert_sound(result, oracle.passing)


@pytest.mark.parametrize("inconclusive", INCONCLUSIVE, ids=lambda outcome: str(outcome))
def test_an_unvisited_order_is_never_treated_as_a_failure(inconclusive):
    """An exhausted sweep with one pass and unvisited orders above it is not INFEASIBLE."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle([("1",)], unknown={("1", "2", "3"): inconclusive})
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact(1),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.UNKNOWN
    assert result.incumbent is None
    assert result.upper_bound == len(ids)
    assert result.exhausted is True


def test_an_exact_budgeted_run_over_real_git_reports_a_partial_bound(repo_factory, tmp_path):
    from rco.runner import run_optimize
    from tests import fixtures

    repo = repo_factory(fixtures.build_interactions_demo)
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=exact(1),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert result.status is not Status.OPTIMAL
    assert result.exhausted is True
    assert result.evaluations <= 1
    assert report["search"]["status"] != "OPTIMAL"
    assert report["search"]["evaluation_budget"] == 1
    assert report["search"]["budget_exhausted"] is True


# -- the verified incumbent never shrinks -----------------------------------------------


def test_a_later_smaller_pass_cannot_replace_a_better_greedy_incumbent():
    """Greedy finds 5, a seeded random subset passes at 3: the incumbent stays 5."""
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = snapshot_of(ids)
    # Greedy in canonical order accepts 1..5. Seed 108 makes the random stage pick {1,6} which
    # passes at size 2; before the fix its stale lower bound (0) let the smaller pass replace it.
    passing = [tuple(ids[:k]) for k in range(1, 6)] + [("1", "6")]
    oracle = Oracle(passing)
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(200, seed=108),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.lower_bound == 5
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2", "3", "4", "5")
    assert len(oracle.calls) > 5
    assert result.lower_bound == len(result.incumbent.candidate.ordered_ids)


# -- accounting: logical vs physical, cache and replay ---------------------------------


def test_cache_hits_count_one_logical_reservation_not_two():
    """A candidate answered from the evidence cache is a logical step, not a physical one."""
    snapshot = snapshot_of(["1", "2", "3"])
    oracle = Oracle([("1",)])

    # A cache-aware evaluator: the second time an order is asked about, it is a cache hit.
    seen: set[tuple[str, ...]] = set()

    def evaluate(order):
        outcome = oracle(order)
        if order in seen:
            from dataclasses import replace

            return replace(outcome, from_cache=True)
        seen.add(order)
        return outcome

    config = budgeted(100)
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=evaluate,
        relations=Relations(),
    )
    assert result.evaluations == result.physical_evaluations + result.cache_hits
    assert result.cache_hits >= 1, "the repeated candidate must be reported as a cache hit"
    assert len(oracle.calls) == result.evaluations
    assert result.evaluations <= 100


def test_a_replayed_checkpoint_counts_as_logical_but_not_physical():
    """Resume: replayed steps consume budget (they were taken) but not physical executions."""
    snapshot = snapshot_of(["1", "2", "3", "4", "5"])
    passing = [("1", "2"), ("1",)]
    oracle = Oracle(passing)

    first = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(4),
        evaluate=oracle,
        relations=Relations(),
        progress=SearchProgress(),
    )
    assert first.evaluations == 4
    assert first.exhausted is True

    progress = SearchProgress()
    # Run once to populate a checkpoint through the public path.
    result_one = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(4),
        evaluate=oracle,
        relations=Relations(),
        progress=progress,
    )
    assert result_one.evaluations == 4

    resumed_oracle = Oracle(passing)
    resumed = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=budgeted(8),
        evaluate=resumed_oracle,
        relations=Relations(),
        progress=progress,
    )
    assert resumed.replayed == 4, "the four recorded observations were replayed"
    assert resumed.physical_evaluations == 0 or resumed.physical_evaluations <= 4
    assert resumed.evaluations == resumed.physical_evaluations + resumed.replayed
    assert len(resumed_oracle.calls) == resumed.physical_evaluations
    assert resumed.evaluations <= 8


def test_physical_and_logical_counts_are_both_reported(repo_factory, tmp_path):
    from rco.runner import run_optimize
    from tests import fixtures

    repo = repo_factory(fixtures.build_all_compatible)
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=budgeted(20),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    accounting = report["accounting"]
    assert accounting["candidate_evaluations"] == result.evaluations
    assert accounting["physical_evaluations"] == result.physical_evaluations
    assert accounting["replayed"] == result.replayed
    assert accounting["candidate_evaluations"] == (
        accounting["physical_evaluations"] + accounting["cache_hits"] + accounting["replayed"]
    )


# -- CLI validation ---------------------------------------------------------------------


def test_cli_rejects_a_zero_evaluation_budget(tmp_path, repo_factory, capsys):
    from rco.cli import main
    from tests import fixtures

    repo = repo_factory(fixtures.build_all_compatible)
    config_path = tmp_path / "rco.yaml"
    config_path.write_text(
        "version: 1\nverification:\n  test:\n    - 'true'\n", encoding="utf-8"
    )
    code = main(
        [
            "optimize",
            "--repo",
            str(repo.path),
            "--config",
            str(config_path),
            "--max-evaluations",
            "0",
            "--output",
            str(tmp_path / "out"),
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "evaluation" in captured.err.lower() or "budget" in captured.err.lower()


def test_config_rejects_a_non_positive_evaluation_budget():
    with pytest.raises(ValueError):
        RunConfig.model_validate({"optimization": {"max_evaluations": 0}})


# -- solver proposal path ---------------------------------------------------------------


def test_solver_proposal_and_repair_share_the_single_ledger():
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = snapshot_of(ids)
    # {1,3,4,5,6} passes (incompatible with 2); singletons pass too.
    passing = [("1", "3", "4", "5", "6")] + [(pr,) for pr in ids]
    for seed in range(4):
        oracle = Oracle(passing)
        config = RunConfig.model_validate(
            {
                "optimization": {
                    "mode": "budgeted",
                    "ordering": "canonical",
                    "workers": 1,
                    "max_evaluations": 40,
                    "seed": seed,
                    "solver": {"enabled": True},
                    "relations": [{"kind": "incompatible", "prs": ["1", "2"]}],
                }
            }
        )
        result = adaptive_search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=config,
            evaluate=oracle,
            relations=Relations(incompatible=(("1", "2"),)),
        )
        assert len(oracle.calls) == result.physical_evaluations <= 40
        assert result.evaluations <= 40


def test_exact_mode_stopped_on_budget_writes_no_checkpoint(repo_factory, tmp_path):
    """Exact mode honours its budget but takes no progress object, so it cannot resume.

    A budget stop in exact mode must clear any checkpoint rather than leave one that a resume
    cannot use: the sweep would have to restart from the top level.
    """
    from rco.runner import run_optimize
    from rco.store import Store, run_key
    from tests import fixtures

    repo = repo_factory(fixtures.build_interactions_demo)
    out = tmp_path / "out"
    report, result = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=exact(1),
        config_path=None,
        output_dir=out,
    )
    assert result.exhausted is True
    key = run_key(report["snapshot"]["digest"], exact(1).resume_digest())
    with Store(out / "state.sqlite3") as store:
        assert store.load_checkpoint(key) is None
