"""Tests for the benchmark adapter interface and five mandatory baseline algorithms."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rco.benchmarks import fixtures as fx
from rco.benchmarks.adapters import (
    ADAPTERS,
    ALGORITHMS,
    adapter_names,
    get_adapter,
    run_adapter,
    run_algorithm,
)
from rco.benchmarks.api import validate_manifest
from rco.solver import cp_sat_available

ROOT = Path(__file__).resolve().parents[1]

def _fixture(case: str = "all-compatible") -> dict:
    return fx.generate_fixtures()[case]

def test_five_algorithms_are_registered_with_stable_interface():
    assert ALGORITHMS == ("fifo", "greedy-small", "random", "exact", "adaptive")
    assert adapter_names() == ALGORITHMS and set(ADAPTERS) == set(ALGORITHMS)
    for name in ALGORITHMS:
        assert get_adapter(name).name == name and callable(get_adapter(name).run)
    assert get_adapter("exhaustive").name == "exact"
    with pytest.raises(ValueError):
        get_adapter("missing")

def test_all_five_run_at_identical_budget_with_explicit_solver():
    fixture = _fixture()
    for name in ALGORITHMS:
        row = run_adapter(name, fixture, budget=8, cache={})
        assert row["algorithm"] == name and row["evaluations"] <= 8
        assert row["cache_hits"] == 0 and row["cache_mode"] == "cold"
        assert row["lower_bound"] <= 3 <= row["upper_bound"] and row["oracle_optimum"] == 3
        assert row["solver_enabled"] is True and row["solver"] is True
        assert row["solver_available"] is cp_sat_available()
        off = run_algorithm(name, fixture, budget=8, cache={}, solver=False)
        assert off["solver_enabled"] is False and off["solver"] is False
    beam = run_algorithm("random", _fixture("one-blocks-many"), budget=4, cache={})
    assert beam["upper_bound_synthesized"] and beam["lower_bound"] <= beam["upper_bound"] == 3

def test_fifo_and_every_adapter_enforce_manifest_budget():
    fixture = _fixture()
    for budget in (1, 2):
        for name in ALGORITHMS:
            row = run_algorithm(name, fixture, budget=budget, seed=17, cache={})
            assert row["evaluations"] <= budget and row["budget"] == budget
            assert row["cache_hits"] <= row["evaluations"]
    fifo = run_algorithm("fifo", fixture, budget=1, cache={})
    assert fifo["evaluations"] == 1 and fifo["selected_ids"] == ["a"]
    for bad in (0, True):
        with pytest.raises(ValueError):
            run_algorithm("fifo", fixture, budget=bad)

def test_cold_and_warm_cache_modes_report_mode_and_hits():
    fixture = _fixture("one-blocks-many")
    for name in ALGORITHMS:
        cache: dict[str, str] = {}
        cold = run_algorithm(name, fixture, budget=8, seed=17, cache=cache, cache_mode="cold")
        assert cold["cache_mode"] == "cold" and cold["cache_hits"] == 0
        assert cold["evaluations"] > 0 and cache
        warm = run_algorithm(name, fixture, budget=8, seed=17, cache=cache, cache_mode="warm")
        assert warm["cache_mode"] == "warm" and 0 < warm["cache_hits"] <= warm["evaluations"]
        assert warm["selected_ids"] == cold["selected_ids"]
        inferred = run_algorithm(name, fixture, budget=8, seed=17, cache=cache)
        assert inferred["cache_mode"] == "warm" and inferred["cache_hits"] > 0
    with pytest.raises(ValueError):
        run_algorithm("fifo", fixture, budget=4, cache_mode="tepid")

def test_pinned_fixture_checksums_are_preserved_and_alias_is_recorded():
    catalogue = json.loads((ROOT / "benchmarks" / "fixture_catalogue.json").read_text())
    entries = {entry["case"]: entry for entry in catalogue["fixtures"]}
    generated = fx.generate_fixtures()
    for case in fx.REQUIRED_CASES:
        assert entries[case]["checksum"] == "sha256:" + fx.fixture_checksum(generated[case])
        row = run_algorithm("greedy-small", generated[case], budget=6, cache={})
        assert row["alias_of"] == "fifo"
        assert any("checksum" in note for note in row.get("notes", []))
    validate_manifest(json.loads((ROOT / "benchmarks" / "smoke_manifest.json").read_text()))

def test_greedy_small_differentiates_when_metadata_differs():
    fixture = {
        "case": "custom-small", "base": {"sha": "0" * 40, "passes": True},
        "candidates": [
            {"id": "a", "sha": "1" * 40, "files": {"a.txt": "a"}, "changed_lines": 10},
            {"id": "b", "sha": "2" * 40, "files": {"b.txt": "b"}, "changed_lines": 1},
            {"id": "c", "sha": "3" * 40, "files": {"c.txt": "c"}, "changed_lines": 5},
        ],
        "ground_truth": {"oracle_optimum": 2, "passing_orders": [["a"], ["a", "b"], ["b"]]},
    }
    fifo = run_algorithm("fifo", fixture, budget=2, cache={})
    small = run_algorithm("greedy-small", fixture, budget=2, cache={})
    assert fifo["selected_ids"] == ["a", "b"] and small["selected_ids"] == ["b"]
    assert small["alias_of"] is None and small["evaluations"] <= 2
