"""Provisioning is not an acceptance verdict.

A setup command prepares the environment; it says nothing about whether the candidate passes.
Treating it as a gate let a configuration with only ``setup`` report PASS, which turns a
successful provisioning step into a "verified" release candidate.

The rule: PASS requires at least one acceptance gate (``build`` or ``test``). A build-only
configuration may pass, but it is labelled build-verified and its coverage says the test gate did
not run. Whitespace-only commands are rejected rather than executed as no-ops.
"""

from __future__ import annotations

import pytest

from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import inspect_repository, run_optimize
from rco.verification import Verifier
from tests import fixtures


def config(*, setup=(), build=(), test=(), **overrides) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "setup": list(setup),
                "build": list(build),
                "test": list(test),
                **overrides,
            }
        }
    )


# -- setup is not an acceptance gate ---------------------------------------------------


def test_setup_only_is_not_an_acceptance_gate(tmp_path):
    """A setup command that exits 0 must not become a PASS."""
    result = Verifier(config(setup=["true"])).verify(tmp_path)
    assert result.outcome is not Outcome.PASS
    assert result.outcome is Outcome.UNRESOLVED


def test_no_gates_at_all_is_unresolved(tmp_path):
    result = Verifier(config()).verify(tmp_path)
    assert result.outcome is Outcome.UNRESOLVED


def test_setup_only_blocks_inspection(tmp_path, repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    report = inspect_repository(
        str(repo.path), "main", config(setup=["true"])
    )
    assert report["ready"] is False
    assert any("acceptance" in item or "build or test" in item for item in report["blocking"])
    assert report["gates"]["acceptance"] is False


def test_setup_only_never_produces_a_verified_candidate(repo_factory, tmp_path):
    """End to end: a setup-only run must not report a verified RC or export one."""
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(setup=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] != str(Outcome.PASS)
    assert report["base_verification"]["coverage_level"] == "none"
    assert report["base_verification"]["coverage"] == {
        "setup": False,
        "build": False,
        "test": False,
    }
    assert report["release_candidate"] is None
    assert report["exported_ref"] is None
    assert report["selected_count"] == 0


# -- build-only is build-verified, not tested -------------------------------------------


def test_build_only_is_build_verified_without_test_coverage(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(build=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["verified"] is True
    assert rc["coverage"]["build"] is True
    assert rc["coverage"]["test"] is False
    assert rc["coverage"]["setup"] is False
    assert rc["coverage_level"] == "build-verified"
    assert rc["tested"] is False


def test_test_only_is_tested(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(test=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["verified"] is True
    assert rc["coverage"]["build"] is False
    assert rc["coverage"]["test"] is True
    assert rc["coverage_level"] == "tested"
    assert rc["tested"] is True


def test_setup_build_test_coverage_records_all_three(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(setup=["true"], build=["true"], test=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["coverage"] == {"setup": True, "build": True, "test": True}
    assert rc["coverage_level"] == "tested"


def test_base_verification_reports_gate_coverage(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(build=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["coverage"] == {
        "setup": False,
        "build": True,
        "test": False,
    }
    assert report["base_verification"]["coverage_level"] == "build-verified"


# -- gate order and short circuit ------------------------------------------------------


def test_setup_then_build_then_test_in_order_with_short_circuit(tmp_path):
    result = Verifier(
        config(
            setup=["touch setup"],
            build=["test -f setup && touch build-seen; exit 1"],
            test=["touch should-not-run"],
        )
    ).verify(tmp_path)
    assert result.outcome is Outcome.BUILD_FAILURE
    assert [step.category for step in result.steps] == ["setup", "build"]
    assert (tmp_path / "build-seen").exists()
    assert not (tmp_path / "should-not-run").exists()


# -- whitespace is not a gate ----------------------------------------------------------


@pytest.mark.parametrize("category", ["setup", "build", "test"])
def test_whitespace_only_gate_is_rejected(category):
    with pytest.raises(ValueError):
        config(**{category: ["   "]})


@pytest.mark.parametrize("category", ["setup", "build", "test"])
def test_blank_command_inside_a_list_is_rejected(category):
    with pytest.raises(ValueError):
        config(**{category: ["true", ""]})


# -- inspection and optimisation agree ------------------------------------------------


def test_inspect_and_report_agree_on_acceptance_readiness(repo_factory, tmp_path):
    """``inspect`` says whether the configuration can verify; the report must agree."""
    repo = repo_factory(fixtures.build_all_compatible)
    inspect = inspect_repository(str(repo.path), "main", config(setup=["true"]))
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(setup=["true"]),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert inspect["ready"] is False
    assert inspect["gates"]["acceptance"] is False
    assert report["release_candidate"] is None
    assert report["base_verification"]["outcome"] != str(Outcome.PASS)

    inspect_ok = inspect_repository(str(repo.path), "main", config(test=["true"]))
    assert inspect_ok["ready"] is True
    assert inspect_ok["gates"] == {
        "setup": False,
        "build": False,
        "test": True,
        "acceptance": True,
        "coverage_level": "tested",
    }


def test_inspect_text_output_names_the_gates_and_coverage(repo_factory, tmp_path, capsys):
    """A human reading `rco inspect` must see that setup alone is not an acceptance gate."""
    from rco.cli import main

    repo = repo_factory(fixtures.build_all_compatible)
    config_path = tmp_path / "rco.yaml"
    config_path.write_text(
        "version: 1\nverification:\n  setup:\n    - 'true'\n", encoding="utf-8"
    )
    code = main(["inspect", "--repo", str(repo.path), "--config", str(config_path)])
    out = capsys.readouterr().out
    assert code == 3
    assert "gates      : setup; coverage none" in out

    config_path.write_text(
        "version: 1\nverification:\n  build:\n    - 'true'\n", encoding="utf-8"
    )
    code = main(["inspect", "--repo", str(repo.path), "--config", str(config_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert "gates      : build; coverage build-verified" in out
    assert "build-verified, not tested" in out
