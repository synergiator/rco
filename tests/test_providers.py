"""Tests for the provider seam.

The seam exists so a new provider cannot change search behaviour. These tests pin the contract:
a provider yields a materialised local repository, an unknown provider fails closed, and the
search consumes the snapshot without knowing where it came from.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from rco.config import RunConfig
from rco.errors import ProviderError, RunError
from rco.models import PullRequest, Snapshot
from rco.providers import Provider, select_provider
from rco.providers.local import LocalProvider
from rco.runner import inspect_repository, run_optimize
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND


def config(**repository) -> RunConfig:
    return RunConfig.model_validate(
        {
            "repository": repository,
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {"workers": 1, "max_evaluations": 40},
        }
    )


# -- provider selection ---------------------------------------------------------------


def test_local_is_the_default_provider():
    assert RunConfig().repository.provider == "local"
    provider = select_provider(RunConfig())
    assert isinstance(provider, LocalProvider)
    assert isinstance(provider, Provider)


def test_unregistered_provider_fails_closed():
    """A provider that is not implemented must never fall back to another provider."""
    config_obj = RunConfig.model_validate({"repository": {"provider": "svn"}})
    with pytest.raises(ProviderError, match="not implemented"):
        select_provider(config_obj)


def test_provider_error_is_a_run_error():
    """The CLI catches RunError; a provider failure must not escape as a traceback."""
    assert issubclass(ProviderError, RunError)


def test_cli_reports_an_unimplemented_provider_cleanly(tmp_path, capsys):
    from rco.cli import main

    config_path = tmp_path / "rco.yaml"
    config_path.write_text(
        "version: 1\nrepository:\n  provider: svn\n", encoding="utf-8"
    )
    code = main(
        ["inspect", "--repo", str(tmp_path), "--config", str(config_path), "--json"]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "not implemented" in err
    assert "Traceback" not in err


# -- local provider behaviour ---------------------------------------------------------


def test_local_provider_resolves_a_directory(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    assert LocalProvider().resolve(str(repo.path)) == str(repo.path.resolve())


@pytest.mark.parametrize(
    "locator",
    ["https://github.com/x/y", "git@github.com:x/y.git", "ssh://git@host/x", "file:///tmp/x"],
)
def test_local_provider_refuses_remote_locators(locator):
    with pytest.raises(ProviderError, match="cannot pin"):
        LocalProvider().resolve(locator)


def test_local_provider_rejects_a_missing_path(tmp_path):
    with pytest.raises(ProviderError, match="not found"):
        LocalProvider().resolve(str(tmp_path / "absent"))


def test_local_provider_returns_a_materialised_repository(repo_factory):
    """The contract downstream relies on: base commit and every PR head exist locally."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = LocalProvider().snapshot(
        str(repo.path), RunConfig().repository, None
    )
    root = Path(snapshot.repo_path)
    assert root.is_dir()
    base = (root / ".git").exists()
    assert base
    for pr in snapshot.prs:
        assert pr.sha and len(pr.sha) == 40
    assert [pr.id for pr in snapshot.prs] == ["1", "2", "3"]


def test_switching_provider_keeps_evidence_for_identical_commits(repo_factory, tmp_path):
    """Cache identity is the snapshot, not the declaration that produced it.

    Two providers that pin the same commits are asking the same question, so verified evidence
    must carry over. Making the provider part of the cache key would silently discard every
    prior verification the first time a repository is re-snapshotted through another provider.
    """
    from rco.runner import CandidateEvaluator
    from rco.store import Store
    from rco.verification import Verifier

    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = LocalProvider().snapshot(str(repo.path), RunConfig().repository, "main")
    candidate = snapshot.canonical_ids[:2]

    keys = []
    remote_cfg = config(provider="github")
    remote_cfg.verification.allow_untrusted_local = True
    for tag, cfg in (("local", config()), ("github", remote_cfg)):
        work_root = tmp_path / tag
        work_root.mkdir()
        with Store(tmp_path / f"{tag}.sqlite3") as store:
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=cfg,
                store=store,
                verifier=Verifier(cfg, work_root),
                work_root=work_root,
            )
            keys.append(evaluator.key_for(candidate))
    assert keys[0] == keys[1]


def test_snapshot_contract_fields_are_frozen(repo_factory):
    """Lane A and lane B both consume this contract; a change here must be deliberate."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = LocalProvider().snapshot(str(repo.path), RunConfig().repository, "main")
    payload = json.loads(json.dumps(snapshot.to_dict()))
    assert set(payload) >= {
        "schema_version",
        "repo_path",
        "repo_identity",
        "base_ref",
        "base_sha",
        "total_open_prs",
        "git_version",
        "prs",
        "excluded",
    }
    pr_fields = set(payload["prs"][0])
    assert pr_fields == {
        "id",
        "ref",
        "sha",
        "title",
        "changed_files",
        "changed_lines",
        "draft",
    }
    # The dataclass and the serialised form must agree, or replay could drift.
    assert set(PullRequest.__slots__) == pr_fields


def test_snapshot_roundtrips_through_serialisation(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    original = LocalProvider().snapshot(str(repo.path), RunConfig().repository, "main")
    restored = Snapshot.from_dict(json.loads(json.dumps(original.to_dict())))
    assert restored.snapshot_digest() == original.snapshot_digest()
    assert [pr.sha for pr in restored.prs] == [pr.sha for pr in original.prs]


# -- end to end through the seam ------------------------------------------------------


def test_optimize_goes_through_the_provider(repo_factory, tmp_path):
    """Milestone-1 behaviour is unchanged: the seam must not alter a selection."""
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["selected_count"] == 3
    assert report["repository"]["provider"] == "local"
    assert report["release_candidate"]["verified"] is True


def test_inspect_goes_through_the_provider(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    payload = inspect_repository(str(repo.path), "main", config())
    assert [pr["id"] for pr in payload["eligible_prs"]] == ["1", "2", "3"]
    assert payload["provider"] == "local"


def test_inspect_reports_the_provider_in_output(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    payload = inspect_repository(str(repo.path), "main", config())
    assert "provider" in payload


def test_persisted_snapshot_replays_offline(repo_factory, tmp_path):
    """A stored snapshot must reproduce the same selection without re-snapshotting.

    The benchmark protocol forbids oracle data reaching a blind run, and replaying a stored
    snapshot is how a run is reproduced after the fact. If loading dropped or reshaped any
    candidate, replay would silently answer a different question.
    """
    from rco.optimization import search
    from rco.runner import CandidateEvaluator
    from rco.store import Store
    from rco.verification import Verifier

    repo = repo_factory(fixtures.build_all_compatible)
    original = LocalProvider().snapshot(str(repo.path), RunConfig().repository, "main")

    def run(snapshot, tag):
        work_root = tmp_path / tag
        work_root.mkdir()
        with Store(tmp_path / f"{tag}.sqlite3") as store:
            store.save_snapshot(snapshot)
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=config(),
                store=store,
                verifier=Verifier(config(), work_root),
                work_root=work_root,
            )
            return search(
                snapshot.canonical_ids,
                snapshot=snapshot,
                config=config(),
                evaluate=evaluator,
            )

    first = run(original, "first")

    with Store(tmp_path / "replay.sqlite3") as store:
        store.save_snapshot(original)
        replayed = store.load_snapshot(original.snapshot_digest())
    assert replayed is not None
    assert replayed.snapshot_digest() == original.snapshot_digest()
    assert replayed.canonical_ids == original.canonical_ids

    second = run(replayed, "second")
    assert first.selected == second.selected
    assert second.status is first.status


def test_seam_keeps_the_search_provider_agnostic(repo_factory, tmp_path):
    """A snapshot from any provider produces the same selection for the same commits.

    This is the property lane B depends on: GitHub ingestion may change how the snapshot is
    built, not how it is optimized.
    """
    repo = repo_factory(fixtures.build_all_compatible)
    from_local, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(),
        config_path=None,
        output_dir=tmp_path / "local",
    )

    from rco.optimization import search
    from rco.store import Store

    snapshot = LocalProvider().snapshot(str(repo.path), RunConfig().repository, "main")
    with Store(tmp_path / "direct.sqlite3") as store:
        store.save_snapshot(snapshot)
        from rco.runner import CandidateEvaluator
        from rco.verification import Verifier

        work_root = tmp_path / "direct-work"
        work_root.mkdir()
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config(),
            store=store,
            verifier=Verifier(config(), work_root),
            work_root=work_root,
        )
        direct = search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=config(),
            evaluate=evaluator,
        )
    assert tuple(from_local["selected_prs"]) == direct.selected
