from __future__ import annotations

import json
import socket
import urllib.request
from pathlib import Path

import pytest

from rco.benchmarks import REQUIRED_CASES, run_manifest, score_frozen
from rco.benchmarks.cli import main

ROOT = Path(__file__).resolve().parents[1]
LOGICAL_FIELDS = ("status", "selected_ids", "lower_bound", "upper_bound", "oracle_optimum")


def _manifest() -> dict:
    return json.loads((ROOT / "benchmarks" / "smoke_manifest.json").read_text(encoding="utf-8"))


def _logical(report: dict) -> dict:
    rows = {}
    for row in report["results"]:
        key = (row["case"], row["algorithm"])
        assert key not in rows
        rows[key] = tuple(tuple(row[f]) if isinstance(row[f], list) else row[f]
                          for f in LOGICAL_FIELDS)
    return rows


def _forbid_network(monkeypatch) -> None:
    def deny(*args, **kwargs):
        raise AssertionError("network access attempted during the offline smoke run")
    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    monkeypatch.setattr(urllib.request, "urlopen", deny)


def test_smoke_manifest_is_offline_and_pins_the_fixture_catalogue():
    manifest = _manifest()
    assert manifest["mode"] == "offline" and manifest["policy"]["network"] is False
    assert (manifest["budget"], manifest["seed"]) == (64, 17)
    assert len(REQUIRED_CASES) == 19 and set(manifest["cases"]) == set(REQUIRED_CASES)
    ref = manifest["fixture_catalogue"]
    assert {"path", "checksum", "license", "revision"} <= set(ref)
    assert ref["checksum"].startswith("sha256:")
    entries = json.loads((ROOT / ref["path"]).read_text(encoding="utf-8"))["fixtures"]
    assert {entry["case"] for entry in entries} == set(REQUIRED_CASES)
    assert all(entry["checksum"].startswith("sha256:") and entry["license"]
               and entry["revision"] for entry in entries)


def test_smoke_run_is_offline_deterministic_and_sound(tmp_path, monkeypatch):
    _forbid_network(monkeypatch)
    manifest = _manifest()
    cold = run_manifest(manifest, output_dir=tmp_path / "results")
    warm = run_manifest(manifest, output_dir=tmp_path / "results")
    fresh = run_manifest(manifest, output_dir=tmp_path / "fresh")
    assert cold["provenance"]["cache_mode"] == "cold"
    assert warm["provenance"]["cache_mode"] == "warm" and warm["provenance"]["cache_hits"] > 0
    assert _logical(cold) == _logical(warm) == _logical(fresh)
    assert {row["case"] for row in cold["results"]} == set(REQUIRED_CASES)
    assert {row["algorithm"] for row in cold["results"]} == set(manifest["algorithms"])
    for row in cold["results"]:
        assert row["evaluations"] <= 64
        assert row["verification_outcome"] != row["status"]
        oracle = row["oracle_optimum"]
        if oracle is None:
            assert row["oracle_gap_percent"] is None
            continue
        assert row["lower_bound"] <= oracle <= row["upper_bound"]
        if row["status"] == "OPTIMAL":
            assert row["lower_bound"] == oracle
        assert (row["oracle_gap_percent"] is None) == (oracle == 0)
    rows = cold["results"]
    assert any(r["oracle_optimum"] == 0 for r in rows)
    unsupported = [r for r in rows if r["verification_outcome"] == "UNSUPPORTED"]
    assert unsupported and all(r["status"] != "PASS" for r in unsupported)


def test_cli_smoke_run_is_offline_and_scorer_rejects_false_optimality(
        tmp_path, monkeypatch, capsys):
    _forbid_network(monkeypatch)
    assert main(["--output-dir", str(tmp_path / "out"), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["provenance"]["suite"] == "smoke"
    assert {row["case"] for row in report["results"]} == set(REQUIRED_CASES)
    witness = tmp_path / "witness.json"
    good = {"status": "OPTIMAL", "selected_ids": ["p2"], "lower_bound": 1, "upper_bound": 1}
    witness.write_text(json.dumps(good), encoding="utf-8")
    scored = score_frozen(witness, {"passing_orders": [["p2"]]})
    assert scored["rows"][0]["oracle_optimum"] == 1
    assert scored["rows"][0]["status"] == "OPTIMAL"
    assert scored["status"] == "OPTIMAL"
    good["selected_ids"] = ["p1"]
    witness.write_text(json.dumps(good), encoding="utf-8")
    with pytest.raises(ValueError):
        score_frozen(witness, {"passing_orders": [["p2"]]})
