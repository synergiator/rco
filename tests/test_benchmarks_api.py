"""Contract tests for the benchmark manifest API and emitted reports."""

from __future__ import annotations

import copy
import csv
import json
from pathlib import Path

import pytest

from rco.benchmarks import api as benchmark_api
from rco.benchmarks import run_manifest

ROOT = Path(__file__).resolve().parents[1]


def _manifest() -> dict:
    return json.loads(
        (ROOT / "benchmarks" / "smoke_manifest.json").read_text(encoding="utf-8"))


def _bad_version(manifest: dict) -> None:
    manifest["schema_version"] = 2


def _non_offline_mode(manifest: dict) -> None:
    manifest["mode"] = "online"


def _wrong_checksum(manifest: dict) -> None:
    manifest["fixture_catalogue"]["checksum"] = "sha256:" + "0" * 64


def _missing_licence(manifest: dict) -> None:
    del manifest["fixture_catalogue"]["license"]


def _unpinned_revision(manifest: dict) -> None:
    manifest["fixture_catalogue"]["revision"] = "main"


def _mismatched_policy(manifest: dict) -> None:
    manifest["policy"] = {"network": True, "ordering": "unordered"}


@pytest.mark.parametrize(
    "mutate",
    [
        _bad_version,
        _non_offline_mode,
        _wrong_checksum,
        _missing_licence,
        _unpinned_revision,
        _mismatched_policy,
    ],
    ids=[
        "bad_version",
        "non_offline_mode",
        "wrong_checksum",
        "missing_licence",
        "unpinned_revision",
        "mismatched_policy",
    ],
)
def test_validation_rejection_raises_before_any_run(tmp_path, monkeypatch, mutate) -> None:
    manifest = copy.deepcopy(_manifest())
    mutate(manifest)

    def fail_if_run(*args, **kwargs):
        raise AssertionError("a benchmark case ran before manifest validation completed")

    monkeypatch.setattr(benchmark_api, "_run_case", fail_if_run)
    output_dir = tmp_path / "results"
    with pytest.raises(ValueError):
        run_manifest(manifest, output_dir=output_dir)
    assert not output_dir.exists()


def test_report_json_matches_returned_dict_and_csv_markdown_are_written(tmp_path) -> None:
    manifest = copy.deepcopy(_manifest())
    manifest["cases"] = ["all-compatible", "failing-base", "flaky"]
    manifest["algorithms"] = ["fifo"]
    manifest["budget"] = 8
    output_dir = tmp_path / "results"

    report = run_manifest(manifest, output_dir=output_dir)

    on_disk = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
    assert on_disk == report

    csv_path = output_dir / "report.csv"
    assert csv_path.is_file()
    with csv_path.open(encoding="utf-8", newline="") as handle:
        csv_rows = list(csv.DictReader(handle))
    assert len(csv_rows) == len(report["results"])
    assert [(row["case"], row["algorithm"]) for row in csv_rows] == [
        (row["case"], row["algorithm"]) for row in report["results"]
    ]

    markdown_path = output_dir / "report.md"
    assert markdown_path.is_file()
    markdown = markdown_path.read_text(encoding="utf-8")
    for row in report["results"]:
        assert row["case"] in markdown
    assert "verification_outcome" in markdown


def test_budget_outcome_status_and_oracle_gap_invariants(tmp_path) -> None:
    manifest = copy.deepcopy(_manifest())
    manifest["cases"] = [
        "all-compatible", "failing-base", "flaky", "infrastructure", "timeout", "tied-optima",
    ]
    manifest["algorithms"] = ["fifo", "adaptive"]
    manifest["budget"] = 8
    report = run_manifest(manifest, output_dir=tmp_path / "results")
    rows = report["results"]

    assert rows
    for row in rows:
        assert row["evaluations"] <= manifest["budget"]
        assert row["verification_outcome"] != row["status"]
        if row["oracle_optimum"] in (None, 0):
            assert row["oracle_gap_percent"] is None
        else:
            assert row["oracle_gap_percent"] is not None
        if row["verification_outcome"] == "UNSUPPORTED":
            assert row["status"] != "PASS"
            assert row["verification_outcome"] != row["status"]

    failing_base = [row for row in rows if row["case"] == "failing-base"]
    assert failing_base
    for row in failing_base:
        assert row["oracle_optimum"] == 0
        assert row["oracle_gap_percent"] is None
        assert row["verification_outcome"] == "UNSUPPORTED"

    unknown = [row for row in rows if row["oracle_optimum"] is None]
    assert unknown
    assert all(row["oracle_gap_percent"] is None for row in unknown)
    assert any(row["oracle_gap_percent"] is not None for row in rows)
