"""Prefix verdicts are cached separately and scoped to the full evidence identity and tree."""

from __future__ import annotations

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import WorktreeAllocator, _fresh_verification, evaluate_candidate
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures

ORDER = ("1", "2", "3")
PR_FILES = frozenset({"alpha.py", "beta.py", "gamma.py"})


def config(**verification) -> RunConfig:
    verification = {"backend": "local", "test": ["true"], "policy": "incremental", **verification}
    return RunConfig.model_validate({"verification": verification})


class Verifier:
    def __init__(self, fail_at: int | None = None) -> None:
        self.seen: list[frozenset[str]] = []
        self.fail_at = fail_at

    def verify(self, worktree):
        pkg = worktree / "src" / "pkg"
        present = frozenset(p.name for p in pkg.glob("*.py")) & PR_FILES
        self.seen.append(present)
        if self.fail_at is not None and len(present) == self.fail_at:
            return GateResult(Outcome.TEST_FAILURE, (), detail="failing prefix")
        return GateResult(Outcome.PASS, (), detail="ok")


def run(repo, snapshot, cfg, verifier, store, work, order=ORDER):
    allocator = WorktreeAllocator(work)
    return evaluate_candidate(
        repo=repo, snapshot=snapshot, config=cfg, verifier=verifier,
        allocator=allocator, order=order, prefix_store=store, reuse_prefixes=True,
    )


def evidence_rows(store, snapshot):
    return store.list_prefix_evidence(snapshot.snapshot_digest())


def test_prefix_verdicts_are_separate_and_reused_only_for_identical_identity(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible).path
    snapshot = git_ops.snapshot_local(repo)
    with Store(tmp_path / "state.sqlite3") as store:
        first = Verifier()
        assert run(repo, snapshot, config(), first, store, tmp_path / "one").passed
        assert len(first.seen) == 3
        assert len(evidence_rows(store, snapshot)) == 2
        assert store.count_prefixes() == 3
        assert store.count_evaluations(snapshot.snapshot_digest()) == 0

        second = Verifier()
        assert run(repo, snapshot, config(), second, store, tmp_path / "two").passed
        assert len(second.seen) == 1, "both prefix verdicts were reused; only final ran"


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"env": {"LANG": "C"}}, 3),
        ({"test": ["false"]}, 3),
        ({"attempts": 2}, 6),
        ({"policy": "final"}, 1),
    ],
)
def test_changed_evidence_identity_is_a_prefix_cache_miss(
    repo_factory, tmp_path, change, expected
):
    repo = repo_factory(fixtures.build_all_compatible).path
    snapshot = git_ops.snapshot_local(repo)
    with Store(tmp_path / "state.sqlite3") as store:
        assert run(repo, snapshot, config(), Verifier(), store, tmp_path / "warm").passed
        verifier = Verifier()
        assert run(repo, snapshot, config(**change), verifier, store, tmp_path / "cold").passed
        assert len(verifier.seen) == expected


def test_equal_pr_sets_in_different_orders_never_share_prefix_evidence(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible).path
    snapshot = git_ops.snapshot_local(repo)
    with Store(tmp_path / "state.sqlite3") as store:
        assert run(repo, snapshot, config(), Verifier(), store, tmp_path / "one").passed
        reordered = Verifier()
        assert run(
            repo, snapshot, config(), reordered, store, tmp_path / "two", order=("2", "1", "3")
        ).passed
        assert len(reordered.seen) == 3, "no reordered prefix reused the first order's evidence"
        assert reordered.seen[0] == {"beta.py"}
        rows = evidence_rows(store, snapshot)
        assert len(rows) == 4 and len({row.prefix_key for row in rows}) == 4
        assert {row.ordered_ids for row in rows} == {("1",), ("1", "2"), ("2",), ("2", "1")}
        old = git_ops.prefix_key("s", ("a" * 40,), git_version="git 2.45")
        new = git_ops.prefix_key("s", ("a" * 40,), git_version="git 2.46")
        assert old != new, "tool versions change the prefix key and therefore the evidence key"


def test_fresh_verification_bypasses_prefix_evidence_and_reexecutes_gates(
    repo_factory, tmp_path, monkeypatch
):
    repo = repo_factory(fixtures.build_all_compatible).path
    snapshot = git_ops.snapshot_local(repo)
    with Store(tmp_path / "state.sqlite3") as store:
        assert run(repo, snapshot, config(), Verifier(), store, tmp_path / "warm").passed
        assert len(evidence_rows(store, snapshot)) == 2

        def forbidden(*args, **kwargs):
            raise AssertionError("fresh verification consulted prefix evidence")

        monkeypatch.setattr(Store, "get_prefix_evidence", forbidden)
        monkeypatch.setattr(Store, "list_prefix_evidence", forbidden)
        fresh = Verifier()
        result = _fresh_verification(
            repo=repo, snapshot=snapshot, config=config(), verifier=fresh,
            work_root=tmp_path / "fresh", order=ORDER,
        )
        assert result.passed and len(fresh.seen) == 3, "fresh re-executed every gate"


def test_failed_or_missing_prefix_object_invalidates_that_prefix_evidence(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible).path
    snapshot = git_ops.snapshot_local(repo)
    with Store(tmp_path / "state.sqlite3") as store:
        assert run(repo, snapshot, config(), Verifier(), store, tmp_path / "warm").passed
        cached = next(
            row for row in evidence_rows(store, snapshot) if row.ordered_ids == ("1", "2")
        )
        cold = config(env={"LANG": "C"})
        result = run(repo, snapshot, cold, Verifier(fail_at=2), store, tmp_path / "cold")
        assert result.outcome is Outcome.TEST_FAILURE
        assert not any(
            row.prefix_key == cached.prefix_key for row in evidence_rows(store, snapshot)
        )
        surviving = evidence_rows(store, snapshot)[0]
        git_ops.run_git(["update-ref", "-d", git_ops.prefix_ref_name(surviving.prefix_key)], repo)
        (repo / ".git" / "objects" / surviving.commit[:2] / surviving.commit[2:]).unlink()
        assert store.get_prefix_evidence(
            surviving.key, prefix_key=surviving.prefix_key, tree=surviving.tree, repo=repo
        ) is None
        assert evidence_rows(store, snapshot) == ()
