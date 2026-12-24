"""CLI contract tests: every command either produces a real result or fails loudly."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rco import __version__
from rco.cli import main
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"rco {__version__}"


def test_help_lists_commands(capsys):
    assert main([]) == 0
    out = capsys.readouterr().out
    for command in ("inspect", "optimize", "verify", "resume", "report"):
        assert command in out


def test_unknown_command_fails():
    with pytest.raises(SystemExit) as exc:
        main(["nonsense"])
    assert exc.value.code != 0


def test_missing_config_fails(tmp_path, capsys):
    code = main(["inspect", "--repo", str(tmp_path), "--config", str(tmp_path / "absent.yaml")])
    assert code == 2
    assert "configuration error" in capsys.readouterr().err


def test_inspect_reports_missing_gates(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config_path = tmp_path / "rco.yaml"
    config_path.write_text("version: 1\n", encoding="utf-8")
    code = main(["inspect", "--repo", str(repo), "--config", str(config_path)])
    out = capsys.readouterr().out
    assert code == 3
    assert "verification.setup/build/test are empty" in out


def test_inspect_json_is_machine_readable(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    config.write_text(
        f"version: 1\nverification:\n  test:\n    - '{PYTEST_COMMAND}'\n", encoding="utf-8"
    )
    assert main(["inspect", "--repo", str(repo), "--config", str(config), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [pr["id"] for pr in payload["eligible_prs"]] == ["1", "2", "3"]
    assert payload["ready"] is True


def test_optimize_emits_report_and_returns_zero(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    output = tmp_path / "run"
    config.write_text(
        f"version: 1\nverification:\n  test:\n    - '{PYTEST_COMMAND}'\n", encoding="utf-8"
    )
    code = main(
        [
            "optimize",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--output",
            str(output),
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0, out
    payload = json.loads(out)
    assert payload["selected_count"] == 3
    assert payload["release_candidate"]["verified"] is True
    assert (output / "report.md").is_file()


def test_optimize_returns_four_when_nothing_verifies(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    config.write_text("version: 1\nverification:\n  test:\n    - 'exit 1'\n", encoding="utf-8")
    code = main(
        [
            "optimize",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--output",
            str(tmp_path / "run"),
        ]
    )
    capsys.readouterr()
    assert code == 4


def test_optimize_returns_four_when_base_passes_but_no_rc_exists(
    tmp_path, repo_factory, capsys
):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    config.write_text(
        f"version: 1\n"
        f"verification:\n  test:\n    - '{PYTEST_COMMAND}'\n"
        "optimization:\n  relations:\n    - kind: must_exclude\n"
        "      prs: ['1', '2', '3']\n",
        encoding="utf-8",
    )
    code = main(
        [
            "optimize",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--output",
            str(tmp_path / "run"),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["base_verification"]["outcome"] == "PASS"
    assert payload["release_candidate"] is None
    assert payload["verification_result"] in {"NOT_RUN", "UNRESOLVED"}
    assert payload["verification_result"] != "PASS"
    assert code == 4


def test_verify_named_candidate(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    config.write_text(
        f"version: 1\nverification:\n  test:\n    - '{PYTEST_COMMAND}'\n", encoding="utf-8"
    )
    code = main(
        [
            "verify",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--candidate",
            "1,3",
            "--output",
            str(tmp_path / "run"),
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "PASS" in out
    assert "1 -> 3" in out


def test_verify_rejects_unknown_pr(tmp_path, repo_factory, capsys):
    repo = repo_factory(fixtures.build_all_compatible)
    config = tmp_path / "rco.yaml"
    config.write_text(
        f"version: 1\nverification:\n  test:\n    - '{PYTEST_COMMAND}'\n", encoding="utf-8"
    )
    code = main(
        [
            "verify",
            "--repo",
            str(repo),
            "--config",
            str(config),
            "--candidate",
            "99",
            "--output",
            str(tmp_path / "run"),
        ]
    )
    assert code == 2
    assert "unknown PR ids" in capsys.readouterr().err


def test_report_renders_persisted_json(tmp_path, capsys):
    report = {
        "repository": {
            "identity": "example",
            "path": "/tmp/example",
            "base_ref": "main",
            "base_sha": "0" * 40,
            "git_version": "git version 2",
            "config_path": None,
        },
        "snapshot": {
            "digest": "d" * 64,
            "created_at": "2000-01-01T00:00:00+00:00",
            "total_open_prs": 1,
            "eligible_prs": 1,
            "ineligible": [],
        },
        "policies": {
            "verification": "final",
            "ordering": "canonical",
            "mode": "budgeted",
            "seed": 1,
        },
        "identity": {},
        "base_verification": {"outcome": "PASS", "detail": ""},
        "search": {
            "status": "FEASIBLE",
            "lower_bound": 1,
            "upper_bound": 1,
            "certified_absolute_gap": 0,
            "certified_relative_gap_percent": 0.0,
            "reason": "test",
            "notes": [],
            "proofs": [],
            "budget_exhausted": False,
        },
        "accounting": {
            "candidate_evaluations": 1,
            "cache_hits": 0,
            "test_executions": 1,
            "git_merges": 1,
            "elapsed_seconds": 0.1,
        },
        "schema_version": 2,
        "search_verdict": "PASS",
        "verification_result": "NOT_RUN",
        "selected_count": 1,
        "selected_prs": ["1"],
        "merge_order": ["1"],
        "excluded_prs": [],
        "release_candidate": None,
        "exported_ref": None,
    }
    path = Path(tmp_path) / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    assert main(["report", "--input", str(path)]) == 0
    out = capsys.readouterr().out
    assert "# RCO report" in out
    assert "| base verification | PASS |" in out
    assert "| historical search verdict | PASS |" in out
    assert "| release-candidate verification | NOT_RUN |" in out


def test_report_missing_file_fails(tmp_path, capsys):
    assert main(["report", "--input", str(tmp_path / "absent.json")]) == 2
    assert "report not found" in capsys.readouterr().err
