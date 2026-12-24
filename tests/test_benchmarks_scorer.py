"""Frozen-witness scorer contract tests using hand-written truth tables."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from rco.benchmarks.scorer import score_frozen


def _write(directory: Path, rows: list[dict]) -> Path:
    path = directory / "witness.json"
    path.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    return path


def _truth(passing: list[list[str]], optimum: int) -> dict:
    return {"case-1": {"passing_orders": passing, "oracle_optimum": optimum}}


def _row(**overrides: object) -> dict:
    row = {
        "case_id": "case-1",
        "order": ["a", "b"],
        "lower_bound": 2,
        "upper_bound": 2,
        "status": "OPTIMAL",
    }
    row.update(overrides)
    return row


def _rejects(rows: list[dict], truth: dict) -> None:
    with tempfile.TemporaryDirectory() as temp:
        path = _write(Path(temp), rows)
        try:
            score_frozen(path, truth)
        except ValueError:
            return
    raise AssertionError(f"witness was unexpectedly accepted: {rows}")


def test_valid_witness_is_accepted_with_separate_result_fields() -> None:
    with tempfile.TemporaryDirectory() as temp:
        result = score_frozen(_write(Path(temp), [_row()]), _truth([["a"], ["a", "b"]], 2))
    assert result["oracle_gap_percent"] == 0.0
    assert result["verification_outcome"] == "PASS"
    assert result["status"] == "OPTIMAL"
    assert result["verification_outcome"] != result["status"]
    assert result["rows"][0]["oracle_optimum"] == 2


def test_false_optimality_is_rejected() -> None:
    truth = _truth([["a"], ["a", "b"]], 2)
    _rejects([_row(order=["a"], lower_bound=1, upper_bound=2)], truth)


def test_false_optimality_with_upper_bound_below_oracle_is_rejected() -> None:
    truth = _truth([["a"], ["b", "c", "d"]], 3)
    _rejects([_row(order=["a"], lower_bound=1, upper_bound=2)], truth)


def test_out_of_bounds_rows_are_rejected() -> None:
    truth = _truth([["a"], ["a", "b"]], 2)
    _rejects([_row(status="FEASIBLE", lower_bound=3, upper_bound=3)], truth)
    _rejects([_row(status="FEASIBLE", lower_bound=0, upper_bound=1)], truth)


def test_invalid_order_is_rejected() -> None:
    truth = _truth([["a"], ["a", "c"]], 2)
    row = _row(order=["c", "a"], lower_bound=1, upper_bound=2, status="FEASIBLE")
    _rejects([row], truth)


def test_unsupported_claim_is_rejected() -> None:
    _rejects([_row(status="CERTIFIED_OPTIMAL")], _truth([["a"], ["a", "b"]], 2))


def test_zero_oracle_optimum_yields_null_gap_without_division() -> None:
    truth = _truth([["a"]], 0)
    row = _row(order=["a"], lower_bound=0, upper_bound=1, status="FEASIBLE")
    with tempfile.TemporaryDirectory() as temp:
        result = score_frozen(_write(Path(temp), [row]), truth)
    assert result["oracle_gap_percent"] is None
    assert result["rows"][0]["oracle_gap_percent"] is None
    encoded = json.dumps(result)
    assert '"oracle_gap_percent": null' in encoded
    assert "Infinity" not in encoded
    assert "NaN" not in encoded


def test_unsupported_with_null_outcome_is_not_reported_as_pass() -> None:
    truth = _truth([["a"], ["a", "b"]], 2)
    row = _row(status="UNSUPPORTED", verification_outcome=None)
    with tempfile.TemporaryDirectory() as temp:
        result = score_frozen(_write(Path(temp), [row]), truth)
    assert result["status"] == "UNSUPPORTED"
    assert result["verification_outcome"] is None
    assert result["verification_outcome"] != "PASS"
    scored = result["rows"][0]
    assert scored["status"] == "UNSUPPORTED"
    assert scored["verification_outcome"] is None
    assert scored["verification_outcome"] != "PASS"
    assert scored["verification_outcome"] != scored["status"]


def test_verification_outcome_is_not_derived_from_status() -> None:
    truth = _truth([["a"], ["a", "b"]], 2)
    row = _row(status="OPTIMAL", verification_outcome="FAIL")
    with tempfile.TemporaryDirectory() as temp:
        result = score_frozen(_write(Path(temp), [row]), truth)
    assert result["status"] == "OPTIMAL"
    assert result["verification_outcome"] == "FAIL"
    assert result["rows"][0]["status"] == "OPTIMAL"
    assert result["rows"][0]["verification_outcome"] == "FAIL"
