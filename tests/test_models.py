"""Unit tests for the domain model, configuration and relation semantics."""

from __future__ import annotations

import pytest

from rco.config import ConfigError, RunConfig, load_config
from rco.models import (
    CONCLUSIVE_FAILURES,
    Evaluation,
    Outcome,
    Snapshot,
    Status,
    digest,
)
from rco.optimization import (
    Relations,
    exhaustive_search,
    greedy_prefix_search,
    independent_set_upper_bound,
    permutations_of,
)


def make_snapshot(ids: list[str]) -> Snapshot:
    from rco.models import PullRequest

    return Snapshot(
        repo_path="/tmp/example",
        repo_identity="example",
        base_ref="main",
        base_sha="0" * 40,
        prs=tuple(
            PullRequest(id=pr, ref=f"refs/heads/pr/{pr}", sha=str(index) * 40)
            for index, pr in enumerate(ids, start=1)
        ),
        total_open_prs=len(ids),
        git_version="git version 2.43.0",
    )


def evaluation(order: tuple[str, ...], outcome: Outcome = Outcome.PASS) -> Evaluation:
    from rco.models import Candidate

    return Evaluation(candidate=Candidate(order), outcome=outcome, duration_ms=1)


# -- configuration -------------------------------------------------------------------


def test_config_defaults_are_conservative():
    config = RunConfig()
    assert config.verification.policy.value == "final"
    assert config.optimization.ordering.value == "canonical"
    assert config.resources.network is False
    assert config.verification.has_gates is False


def test_container_backend_requires_image():
    with pytest.raises(ValueError, match="requires verification.image"):
        RunConfig.model_validate({"verification": {"backend": "container"}})


def test_config_rejects_unknown_keys(tmp_path):
    path = tmp_path / "rco.yaml"
    path.write_text("version: 1\ninvalid_section: {}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown configuration keys"):
        load_config(path)


def test_config_rejects_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_config(tmp_path / "absent.yaml")


def test_config_digest_changes_with_semantics():
    first = RunConfig()
    second = RunConfig.model_validate({"verification": {"test": ["pytest"]}})
    assert first.config_digest() != second.config_digest()
    assert first.environment_digest() != second.environment_digest()


def test_example_configuration_loads():
    from pathlib import Path

    example = Path(__file__).parents[1] / "examples" / "rco.yaml"
    config = load_config(example)
    assert config.verification.policy.value == "final"
    assert config.verification.test


# -- model semantics -----------------------------------------------------------------


def test_digest_is_stable_and_order_insensitive_for_mappings():
    assert digest({"a": 1, "b": 2}) == digest({"b": 2, "a": 1})
    assert digest({"a": 1}) != digest({"a": 2})


def test_snapshot_canonical_orders_and_rejects_unknown():
    snapshot = make_snapshot(["2", "1", "10"])
    assert snapshot.canonical(["10", "1"]) == ("1", "10")
    with pytest.raises(KeyError):
        snapshot.canonical(["99"])


def test_inconclusive_outcomes_are_not_conclusive():
    assert Outcome.TIMEOUT not in CONCLUSIVE_FAILURES
    assert Outcome.INFRASTRUCTURE_FAILURE not in CONCLUSIVE_FAILURES
    assert Outcome.FLAKY not in CONCLUSIVE_FAILURES
    assert Outcome.TEST_FAILURE in CONCLUSIVE_FAILURES


# -- relations -----------------------------------------------------------------------


def test_relations_parse_and_apply():
    relations = Relations.from_config(
        [
            {"kind": "must_include", "prs": ["1"]},
            {"kind": "must_exclude", "prs": ["4"]},
            {"kind": "incompatible", "prs": ["2", "3"]},
            {"kind": "depends_on", "prs": ["5", "1"]},
            {"kind": "group", "prs": ["6", "7"]},
        ],
        ["1", "2", "3", "4", "5", "6", "7"],
    )
    assert relations.admissible(["1", "2"])
    assert not relations.admissible(["2", "3"])
    assert not relations.admissible(["1", "2", "4"])
    assert not relations.admissible(["5"])
    assert relations.admissible(["1", "5"])
    assert relations.admissible(["1", "6", "7"])
    assert not relations.admissible(["1", "6"])


def test_contradictory_relations_are_rejected():
    with pytest.raises(ValueError, match="contradictory"):
        Relations.from_config(
            [
                {"kind": "must_include", "prs": ["1"]},
                {"kind": "must_exclude", "prs": ["1"]},
            ],
            ["1"],
        )


def test_upper_bound_accounts_for_matching_and_exclusions():
    relations = Relations.from_config(
        [
            {"kind": "incompatible", "prs": ["1", "2"]},
            {"kind": "must_exclude", "prs": ["3"]},
        ],
        ["1", "2", "3", "4"],
    )
    assert independent_set_upper_bound(["1", "2", "3", "4"], relations) == 2


def test_permutations_are_deterministic_and_bounded():
    first = permutations_of(["1", "2", "3"], 4, 7)
    second = permutations_of(["1", "2", "3"], 4, 7)
    assert first == second
    assert first[0] == ("1", "2", "3")
    assert len(first) == 4


def test_permutation_size_guard_no_longer_degrades_to_canonical_only():
    ids = ["1", "2", "3", "4"]
    orders = permutations_of(ids, 8, 7, max_size=3)
    assert len(orders) == 8
    assert len(set(orders)) == len(orders)
    assert orders[0] == ("1", "2", "3", "4")
    assert orders[1] == ("4", "3", "2", "1")


# -- baselines against an in-memory oracle -------------------------------------------


def _oracle(accepted: set[frozenset[str]]):
    def evaluate(order: tuple[str, ...]):
        outcome = Outcome.PASS if frozenset(order) in accepted else Outcome.TEST_FAILURE
        return evaluation(order, outcome)

    return evaluate


def test_greedy_prefix_keeps_only_passing_extensions():
    snapshot = make_snapshot(["1", "2", "3"])
    config = RunConfig()
    evaluate = _oracle({frozenset({"1"}), frozenset({"1", "3"}), frozenset({"1", "2", "3"})})
    result = greedy_prefix_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        order=snapshot.canonical_ids,
        config=config,
        evaluate=evaluate,
        relations=Relations(),
    )
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "3")


def test_exhaustive_finds_optimum_despite_non_monotonicity():
    snapshot = make_snapshot(["1", "2", "3"])
    config = RunConfig.model_validate({"optimization": {"mode": "exact"}})
    accepted = {frozenset({"1", "2", "3"})}
    evaluate = _oracle(accepted)
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=evaluate,
        relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.lower_bound == 3


def test_exhaustive_reports_infeasible_when_all_fail():
    snapshot = make_snapshot(["1", "2"])
    config = RunConfig.model_validate({"optimization": {"mode": "exact"}})
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=_oracle(set()),
        relations=Relations(),
    )
    assert result.status is Status.INFEASIBLE
    assert result.upper_bound == 0


def test_exhaustive_refuses_oversized_instance():
    snapshot = make_snapshot([str(index) for index in range(1, 6)])
    config = RunConfig.model_validate({"optimization": {"exhaustive_limit": 3}})
    with pytest.raises(ValueError, match="refuses"):
        exhaustive_search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=config,
            evaluate=_oracle(set()),
            relations=Relations(),
        )
