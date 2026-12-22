"""Recover from a failed fresh verification using the ranked shortlist of verified witnesses.

The defect this pins: search kept a single incumbent and final verification checked only that one.
When the incumbent failed its independent recheck, the run stopped even if another verified
candidate existed, the contradicted PASS stayed in the evidence cache as certifying evidence, and
the returned result still advertised the search's optimality claim and lower bound.

The rules exercised here:

* search records every distinct PASS witness it observed (not only the adopted incumbent);
* final verification walks a deterministic ranked shortlist (cardinality descending, canonical
  tie-break) within a final-verification budget separate from the search budget;
* a contradiction quarantines the earlier PASS in the persistent store, so a later invocation
  cannot replay it as certifying evidence, and the old PASS is not turned into a proven failure;
* a surviving freshly verified candidate replaces the incumbent, with bounds and status
  reconstructed from valid evidence, and no candidate reproducing leaves no RC and a zero lower
  bound.
"""

from __future__ import annotations

from dataclasses import replace

from rco import git_ops, runner
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome, Status
from rco.optimization import SearchResult, adaptive_search, exhaustive_search
from rco.runner import CandidateEvaluator, run_optimize
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures
from tests.independent_oracle import Oracle, snapshot_of

PR_FILES = ["alpha.py", "beta.py", "gamma.py"]


def config(
    *,
    mode: str = "exact",
    ordering: str = "canonical",
    budget: int = 400,
    final_budget: int = 5,
    attempts: int = 1,
    **optimization,
) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["true"],
                "attempts": attempts,
                "final_verification_budget": final_budget,
            },
            "optimization": {
                "mode": mode,
                "ordering": ordering,
                "workers": 1,
                "max_evaluations": budget,
                **optimization,
            },
        }
    )


def pr_count(path) -> int:
    pkg = path / "src" / "pkg"
    if not pkg.is_dir():
        return 0
    return len({item.name for item in pkg.glob("*.py")} & set(PR_FILES))


def optimize(repo, cfg, output, **kwargs):
    return run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=cfg,
        config_path=None,
        output_dir=output,
        **kwargs,
    )


class FreshFailsFirst:
    """Wraps ``_fresh_verification`` so the first call returns FLAKY instead of its verdict."""

    def __init__(self, outcome: Outcome = Outcome.FLAKY) -> None:
        self.source = runner._fresh_verification
        self.outcome = outcome
        self.tried: list[tuple[str, ...]] = []

    def __call__(self, **kwargs):
        order = tuple(kwargs["order"])
        self.tried.append(order)
        result = self.source(**kwargs)
        if len(self.tried) == 1:
            return replace(
                result,
                outcome=self.outcome,
                detail="injected contradictory fresh verification",
            )
        return result


# -- 1. the shortlist and the fallback ----------------------------------------------------


def test_fresh_failure_uses_next_verified_witness(repo_factory, tmp_path, monkeypatch):
    """Exact search finds three passing pairs; the first fresh check is contradicted.

    The second pair reproduces, so it is exported with revised selected IDs and lower bound.
    """
    repo = repo_factory(fixtures.build_all_compatible)

    def gate(self, path):
        if pr_count(path) == 3:
            return GateResult(Outcome.TEST_FAILURE, (), detail="full set fails")
        return GateResult(Outcome.PASS, (), detail="smaller set passes")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    fresh = FreshFailsFirst()
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    report, result = optimize(repo.path, config(mode="exact"), tmp_path / "out")

    assert len(fresh.tried) >= 2, "a contradicted candidate must fall back to the next witness"
    assert fresh.tried[0] != fresh.tried[1]
    assert report["release_candidate"]["verified"] is True
    assert report["selected_prs"] == list(fresh.tried[-1])
    assert report["selected_count"] == len(fresh.tried[-1]) == result.lower_bound == 2
    assert report["release_candidate"]["merge_order"] == report["selected_prs"]
    assert report["exported_ref"]
    # FLAKY is not proof; a tied witness still attains the certified upper bound of 2.
    if result.status is Status.OPTIMAL:
        assert result.lower_bound == result.upper_bound == 2

    final = report["final_verification"]
    assert final["verified"] is True
    assert final["fallback"] is True
    assert final["attempted"] == len(fresh.tried)
    assert [item["order"] for item in final["attempts"]] == [list(o) for o in fresh.tried]
    assert final["attempts"][0]["outcome"] == str(Outcome.FLAKY)
    assert final["attempts"][-1]["outcome"] == str(Outcome.PASS)
    assert final["contradicted"] == [list(fresh.tried[0])]
    # The original search verdict is reported separately from the verified RC: search itself
    # settled on the first pair in canonical order, and the fallback moved to the next pair.
    original = report["search"]["original"]
    assert original["selected"] == ["1", "2"]
    assert original["lower_bound"] == 2
    assert original["status"] == str(Status.OPTIMAL)
    assert report["search"]["lower_bound"] == 2
    assert report["selected_prs"] == ["1", "3"]


def test_equal_cardinality_fallback_ordering_is_reproducible(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(fixtures.build_all_compatible)
    first_run: list[tuple[str, ...]] = []
    second_run: list[tuple[str, ...]] = []

    def gate(self, path):
        if pr_count(path) == 3:
            return GateResult(Outcome.TEST_FAILURE, (), detail="full set fails")
        return GateResult(Outcome.PASS, (), detail="smaller set passes")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    for index, tried in enumerate((first_run, second_run)):
        fresh = FreshFailsFirst()
        monkeypatch.setattr(runner, "_fresh_verification", fresh)
        report, _ = optimize(repo.path, config(mode="exact"), tmp_path / f"out-{index}")
        tried.extend(fresh.tried)
        assert report["selected_prs"] == list(fresh.tried[-1])
        monkeypatch.setattr(runner, "_fresh_verification", fresh.source)
    assert first_run == second_run == [("1", "2"), ("1", "3")]


def test_ranked_shortlist_is_cardinality_descending_then_canonical():
    """The tie-break is explicit and stable: larger first, then canonical order."""
    result = SearchResult(status=Status.FEASIBLE)
    for order in (("2", "3"), ("1",), ("1", "3"), ("2",), ("1", "2")):
        result.note_witness(
            Evaluation(candidate=Candidate(order), outcome=Outcome.PASS, duration_ms=0)
        )
    ranked = result.ranked_witnesses(["1", "2", "3"])
    assert [item.candidate.ordered_ids for item in ranked] == [
        ("1", "2"),
        ("1", "3"),
        ("2", "3"),
        ("1",),
        ("2",),
    ]


def test_search_records_every_passing_witness_not_only_the_adopted_one():
    """Exact search stops at the first pass but its level batch observed every pair."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle([("1", "2"), ("1", "3"), ("2", "3")])
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config(mode="exact"),
        evaluate=oracle,
        relations=__import__("rco.optimization", fromlist=["Relations"]).Relations(),
    )
    assert result.incumbent is not None
    assert result.selected == ("1", "2")
    assert {item.candidate.ordered_ids for item in result.witnesses} == {
        ("1", "2"),
        ("1", "3"),
        ("2", "3"),
    }
    ranked = [item.candidate.ordered_ids for item in result.ranked_witnesses(ids)]
    assert ranked == [("1", "2"), ("1", "3"), ("2", "3")]


def test_adaptive_search_records_intermediate_greedy_witnesses():
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle([("1",), ("1", "2")])
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config(mode="budgeted", budget=50),
        evaluate=oracle,
        relations=__import__("rco.optimization", fromlist=["Relations"]).Relations(),
    )
    ranked = [item.candidate.ordered_ids for item in result.ranked_witnesses(ids)]
    assert ranked == [("1", "2"), ("1",)]


# -- 2. no candidate reproduces -----------------------------------------------------------


def test_all_fresh_failures_never_export_or_report_verified(repo_factory, tmp_path, monkeypatch):
    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification

    def fail(**kwargs):
        return replace(original(**kwargs), outcome=Outcome.FLAKY)

    monkeypatch.setattr(runner, "_fresh_verification", fail)
    report, result = optimize(repo.path, config(), tmp_path / "out")

    assert not (report["release_candidate"] or {}).get("verified")
    assert report["exported_ref"] is None
    assert result.status is not Status.OPTIMAL
    assert result.status is Status.UNKNOWN
    assert result.lower_bound == 0
    assert report["release_candidate"]["verified"] is False
    assert report["selected_count"] == len(report["selected_prs"])
    assert report["final_verification"]["verified"] is False
    assert report["final_verification"]["fallback"] is False
    assert report["final_verification"]["attempts"]
    assert report["search"]["lower_bound"] == 0


def test_a_smaller_fallback_downgrades_optimality_and_reconstructs_the_lower_bound(
    repo_factory, tmp_path, monkeypatch
):
    """Search is OPTIMAL at 2; the 2-PR incumbent is contradicted; the 1-PR witness reproduces."""
    repo = repo_factory(fixtures.build_all_compatible)
    fresh_phase = {"active": False}

    def gate(self, path):
        if fresh_phase["active"] and pr_count(path) >= 2:
            return GateResult(Outcome.TEST_FAILURE, (), detail="fresh recheck fails")
        return GateResult(Outcome.PASS, (), detail="search phase passes")

    real_fresh = runner._fresh_verification

    def fresh(**kwargs):
        fresh_phase["active"] = True
        try:
            return real_fresh(**kwargs)
        finally:
            fresh_phase["active"] = False

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    cfg = config(
        mode="budgeted",
        budget=100,
        relations=[{"kind": "incompatible", "prs": ["2", "3"]}],
    )
    report, result = optimize(repo.path, cfg, tmp_path / "out")

    # Greedy observed a 1-PR witness and the 2-PR incumbent; the matching bound is 2, so the
    # search verdict was OPTIMAL at 2.
    assert report["search"]["original"]["status"] == str(Status.OPTIMAL)
    assert report["search"]["original"]["lower_bound"] == 2
    assert report["search"]["original"]["selected"] == ["1", "2"]
    assert result.status is Status.FEASIBLE, "a smaller verified witness cannot keep OPTIMAL"
    assert result.lower_bound == 1
    assert result.upper_bound == 2
    assert report["selected_prs"] == ["1"]
    assert report["release_candidate"]["verified"] is True
    assert report["exported_ref"]
    assert report["final_verification"]["fallback"] is True
    assert report["search"]["status"] == str(Status.FEASIBLE)
    assert report["search"]["lower_bound"] == 1


# -- 3. quarantine of contradicted evidence -----------------------------------------------


def test_contradicted_pass_is_quarantined_and_not_reused_next_invocation(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    output = tmp_path / "out"

    def gate(self, path):
        if pr_count(path) == 3:
            return GateResult(Outcome.TEST_FAILURE, (), detail="full set fails")
        return GateResult(Outcome.PASS, (), detail="smaller set passes")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    fresh = FreshFailsFirst()
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    cfg = config(mode="exact", final_budget=1)
    first, first_result = optimize(repo.path, cfg, output)
    assert not (first["release_candidate"] or {}).get("verified")
    assert first["final_verification"]["exhausted"] is True
    assert first_result.lower_bound == 0
    contradicted = tuple(first["final_verification"]["attempts"][0]["order"])
    assert fresh.tried == [contradicted]

    snapshot = git_ops.snapshot_local(repo.path)
    key = CandidateEvaluator(
        snapshot=snapshot,
        config=cfg,
        store=Store(output / "state.sqlite3"),
        verifier=runner.Verifier(cfg, output / "worktrees"),
        work_root=output / "worktrees",
    ).key_for(contradicted)
    with Store(output / "state.sqlite3") as store:
        assert store.is_quarantined(key) is True
        assert store.get_evaluation(key) is None, "the contradicted PASS is not readable"
        record = store.get_quarantine(key)
        assert record is not None
        assert record["observed_outcome"] == str(Outcome.FLAKY)
        assert "conflicting" in record["reason"] or "unresolved" in record["reason"]
        # A later write for the same key is refused while the quarantine stands.
        wrote = store.put_evaluation(
            key,
            snapshot.snapshot_digest(),
            Evaluation(candidate=Candidate(contradicted), outcome=Outcome.PASS, duration_ms=0),
        )
        assert wrote is False
        assert store.get_evaluation(key) is None

    # Next invocation: the contradicted candidate must be evaluated physically, not served
    # from the cache, before it can be exported.
    monkeypatch.setattr(runner, "_fresh_verification", fresh.source)
    physical: list[tuple[str, ...]] = []
    real_evaluate = CandidateEvaluator._evaluate_fresh

    def spy_evaluate(self, candidate):
        physical.append(tuple(candidate))
        return real_evaluate(self, candidate)

    monkeypatch.setattr(CandidateEvaluator, "_evaluate_fresh", spy_evaluate)
    second, second_result = optimize(repo.path, cfg, output)
    assert contradicted in physical, "quarantined evidence must not be replayed from cache"
    assert second_result.lower_bound >= 1
    assert second["release_candidate"]["verified"] is True
    # The second run re-verified physically; that fresh PASS lifts the quarantine.
    assert second["final_verification"]["quarantine_lifted"] == [list(contradicted)]
    with Store(output / "state.sqlite3") as store:
        assert store.is_quarantined(key) is False
        assert store.get_evaluation(key) is not None


def test_a_contradictory_fresh_failure_is_not_converted_into_a_proven_failure(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    fresh = FreshFailsFirst(Outcome.TEST_FAILURE)
    monkeypatch.setattr(runner, "_fresh_verification", fresh)

    report, result = optimize(
        repo.path, config(mode="exact", final_budget=1), tmp_path / "out"
    )
    final = report["final_verification"]
    assert final["attempts"][0]["outcome"] == str(Outcome.TEST_FAILURE)
    assert final["contradicted"] == [final["attempts"][0]["order"]]
    assert result.status is Status.UNKNOWN
    assert result.lower_bound == 0
    assert report["exported_ref"] is None
    # Search proofs are failure records about other assignments; the contradicted PASS adds no
    # newly proven no-good and the candidate is not asserted to be a proven failure.
    for proof in report["search"]["proofs"]:
        assert proof["kind"] != "fresh_contradiction"
    assert any(
        "conflicting" in note or "unresolved" in note or "quarantin" in note
        for note in report["search"]["notes"]
    )


# -- 4. explicit final-verification budget ------------------------------------------------


def test_budget_exhausted_during_fallback_is_explicit_and_exports_nothing(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification
    tried: list[tuple[str, ...]] = []

    def gate(self, path):
        if pr_count(path) == 3:
            return GateResult(Outcome.TEST_FAILURE, (), detail="full set fails")
        return GateResult(Outcome.PASS, (), detail="smaller set passes")

    def fail(**kwargs):
        tried.append(tuple(kwargs["order"]))
        return replace(original(**kwargs), outcome=Outcome.FLAKY)

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "_fresh_verification", fail)
    report, result = optimize(
        repo.path, config(mode="exact", budget=100, final_budget=1), tmp_path / "out"
    )
    final = report["final_verification"]
    assert final["budget"] == 1
    assert final["attempted"] == 1 == len(tried)
    assert final["exhausted"] is True
    assert final["verified"] is False
    assert not (report["release_candidate"] or {}).get("verified")
    assert report["exported_ref"] is None
    assert result.status is Status.UNKNOWN
    assert result.lower_bound == 0
    assert any("final-verification budget" in note for note in report["search"]["notes"])


def test_the_final_verification_budget_is_separate_from_the_search_budget():
    """The final budget bounds final rechecks; it never changes the verification contract."""
    first = config(mode="budgeted", budget=10, final_budget=1)
    second = config(mode="budgeted", budget=10, final_budget=9)
    assert first.environment_digest() == second.environment_digest()
    assert first.evidence_identity() == second.evidence_identity()
    # A resume changes how many final rechecks are allowed, not which search it is.
    assert first.resume_digest() == second.resume_digest()
    # The search budget itself still changes the configuration digest.
    other = config(mode="budgeted", budget=11, final_budget=1)
    assert first.config_digest() != other.config_digest()


# -- 5. coherent report -------------------------------------------------------------------


def test_report_selected_ids_sha_and_verified_flag_are_coherent(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible)

    def gate(self, path):
        if pr_count(path) == 3:
            return GateResult(Outcome.TEST_FAILURE, (), detail="full set fails")
        return GateResult(Outcome.PASS, (), detail="smaller set passes")

    monkeypatch.setattr(runner.Verifier, "verify", gate)
    monkeypatch.setattr(runner, "_fresh_verification", FreshFailsFirst())

    report, _ = optimize(repo.path, config(mode="exact"), tmp_path / "out")
    selected = report["selected_prs"]
    rc = report["release_candidate"]
    assert rc["verified"] is True
    assert selected == rc["merge_order"] == report["final_verification"]["selected"]
    assert report["selected_count"] == len(selected) == 2
    assert report["verification_result"] == str(Outcome.PASS)
    assert report["exported_ref"]
    head = git_ops.run_git(["rev-parse", report["exported_ref"]], repo.path).stdout.strip()
    assert head == rc["result_sha"]
    eligible = {pr.id for pr in git_ops.snapshot_local(repo.path).prs}
    excluded = {item["id"] for item in report["excluded_prs"]}
    assert set(selected) | excluded == eligible
    assert set(selected) & excluded == set()


def test_healthy_run_has_one_final_attempt_and_no_fallback(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, result = optimize(repo.path, config(mode="exact"), tmp_path / "out")
    final = report["final_verification"]
    assert final["verified"] is True
    assert final["fallback"] is False
    assert final["attempted"] == 1
    assert final["contradicted"] == []
    assert final["exhausted"] is False
    assert result.status is Status.OPTIMAL
    assert report["selected_prs"] == ["1", "2", "3"]
