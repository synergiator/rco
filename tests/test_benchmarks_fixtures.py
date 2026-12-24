"""Tests for offline deterministic benchmark fixtures and independent ground truth."""

from __future__ import annotations

import ast
import socket
from pathlib import Path

import rco.benchmarks.fixtures as fixtures

EXPECTED_CASES = (
    "all-compatible", "one-blocks-many", "pairwise-textual", "pairwise-semantic",
    "three-way-semantic", "dependencies", "dependency-cycle", "duplicate",
    "nonmonotone-repair", "joint-pass", "order-sensitive", "prefix-failure", "flaky",
    "infrastructure", "failing-base", "tied-optima", "timeout", "stale-cache", "resume",
)

EXPECTED_OPTIMA = {
    "all-compatible": 3, "one-blocks-many": 2, "pairwise-textual": 2, "pairwise-semantic": 2,
    "three-way-semantic": 2, "dependencies": 2, "dependency-cycle": 1, "duplicate": 1,
    "nonmonotone-repair": 2, "joint-pass": 2, "order-sensitive": 2, "prefix-failure": 3,
    "flaky": None, "infrastructure": None, "failing-base": 0, "tied-optima": 2,
    "timeout": None, "stale-cache": 2, "resume": 3,
}


def _imported_modules() -> set[str]:
    source = Path(fixtures.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_required_cases_exact():
    assert fixtures.REQUIRED_CASES == EXPECTED_CASES
    assert len(set(fixtures.REQUIRED_CASES)) == 19
    assert fixtures.SMOKE_SEED == 17


def test_generation_is_byte_identical_for_same_seed():
    first = fixtures.serialize_fixtures(fixtures.generate_fixtures(fixtures.SMOKE_SEED))
    second = fixtures.serialize_fixtures(fixtures.generate_fixtures(17))
    third = fixtures.serialize_fixtures(fixtures.generate_fixtures())
    assert first == second == third
    other = fixtures.serialize_fixtures(fixtures.generate_fixtures(18))
    assert other != first


def test_all_cases_and_metadata_present():
    generated = fixtures.generate_fixtures()
    assert tuple(generated) == fixtures.REQUIRED_CASES
    for name, fixture in generated.items():
        assert fixture["case"] == name
        assert fixture["seed"] == 17
        assert "local normalized" in fixture["schema_description"].lower()
        metadata = fixture["metadata"]
        assert metadata["licence"] == fixtures.LICENCE
        assert metadata["pinned_revision"] == fixtures.PINNED_REVISION
        assert len(metadata["sha256"]) == 64
        assert fixtures.fixture_checksum(fixture) == metadata["sha256"]


def test_checksums_are_stable_across_runs():
    first = fixtures.generate_fixtures()
    second = fixtures.generate_fixtures()
    for name in fixtures.REQUIRED_CASES:
        checksum = first[name]["metadata"]["sha256"]
        assert checksum == second[name]["metadata"]["sha256"]
        assert checksum == fixtures.fixture_checksum(second[name])


def test_truth_tables_are_independent_and_exhaustive():
    imported = _imported_modules()
    assert not any(module.startswith("rco") for module in imported)
    assert not any("search" in module or "optimi" in module for module in imported)
    assert not hasattr(fixtures, "exhaustive_search")
    assert not hasattr(fixtures, "solve")

    generated = fixtures.generate_fixtures()
    truth = fixtures.ground_truths()
    assert tuple(truth) == fixtures.REQUIRED_CASES
    for name, expected in EXPECTED_OPTIMA.items():
        ground = truth[name]
        fixture_truth = generated[name]["ground_truth"]
        assert ground.oracle_optimum == expected
        assert fixture_truth["oracle_optimum"] == expected
        assert fixture_truth["passing_orders"] == [list(o) for o in ground.passing_orders]

        ids = tuple(candidate["id"] for candidate in generated[name]["candidates"])
        all_orders = set(fixtures.enumerate_orders(ids))
        passing = set(ground.passing_orders)
        inconclusive = set(ground.inconclusive_orders)
        assert passing.isdisjoint(inconclusive)
        assert passing <= all_orders and inconclusive <= all_orders
        assert len(passing) + len(inconclusive) <= len(all_orders)
        best = max((len(order) for order in passing), default=0)
        unknown_above = any(len(order) > best for order in inconclusive)
        assert ground.oracle_optimum == (None if unknown_above else best)

    nonmonotone = truth["nonmonotone-repair"]
    assert ("a",) not in nonmonotone.passing_orders
    assert ("a", "b") in nonmonotone.passing_orders
    assert truth["failing-base"].passing_orders == ()


def test_no_network_access():
    imported = _imported_modules()
    network = {"socket", "urllib", "http", "requests", "httpx", "ftplib", "asyncio"}
    assert not (imported & network)
    assert "subprocess" not in imported

    original_socket = socket.socket

    def blocked(*args, **kwargs):
        raise AssertionError("fixture generation attempted network access")

    socket.socket = blocked
    try:
        generated = fixtures.generate_fixtures()
        assert len(generated) == 19
    finally:
        socket.socket = original_socket
