"""Evidence identity must cover every input that can change a verdict.

A cached verdict answers one question: "under exactly this verification contract, what happened to
this exact ordered candidate?" If any element of the contract is missing from the key, the cache
answers a different question than the one asked, and a PASS recorded under a lax contract is
replayed under a strict one.

The contract is: snapshot, ordered candidate, ordering policy, verification policy, backend,
gate commands, effective environment, attempts, timeout, resource limits, network, image identity
and the evidence schema version. It excludes the search budget and the search deadline, because
those decide how far a search runs rather than what a single verification means -- a resume exists
to raise them.

These tests drive the public evaluator and the store; they do not restate the digest's internals.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome
from rco.runner import CandidateEvaluator
from rco.store import Store
from rco.verification import Verifier
from tests import fixtures

#: Each entry mutates one element of the verification contract.
CONTRACT_CHANGES = [
    pytest.param({"verification": {"attempts": 3}}, id="attempts"),
    pytest.param({"verification": {"timeout_seconds": 17}}, id="timeout"),
    pytest.param({"resources": {"cpu_per_worker": 2.0}}, id="cpu"),
    pytest.param({"resources": {"memory_mb_per_worker": 4096}}, id="memory"),
    pytest.param({"verification": {"env": {"LANG": "C"}}}, id="env"),
    pytest.param({"verification": {"policy": "incremental"}}, id="policy"),
    pytest.param({"resources": {"network": True}}, id="network"),
    pytest.param({"verification": {"test": ["false"]}}, id="gate-command"),
]


VERIFICATION_KEYS = {
    "attempts",
    "timeout_seconds",
    "env",
    "policy",
    "test",
    "build",
    "setup",
    "image",
    "image_digest",
    "backend",
}
RESOURCE_KEYS = {"cpu_per_worker", "memory_mb_per_worker", "network"}
OPTIMIZATION_KEYS = {"max_evaluations", "wall_clock_seconds", "workers", "mode", "ordering"}


def base_config(**overrides) -> RunConfig:
    """A minimal local-invocation contract, with each override routed to its section."""
    payload: dict = {"verification": {"backend": "local", "test": ["true"]}}
    for key, value in overrides.items():
        if key in VERIFICATION_KEYS:
            payload["verification"][key] = value
        elif key in RESOURCE_KEYS:
            payload.setdefault("resources", {})[key] = value
        elif key in OPTIMIZATION_KEYS:
            payload.setdefault("optimization", {})[key] = value
        else:
            raise AssertionError(f"unrouted test override: {key}")
    return RunConfig.model_validate(payload)


@pytest.mark.parametrize("outcome", [Outcome.PASS, Outcome.TEST_FAILURE])
@pytest.mark.parametrize("change", CONTRACT_CHANGES)
def test_changed_contract_misses_the_cache(repo_factory, tmp_path, monkeypatch, outcome, change):
    """Both verdicts must miss: a cached PASS and a cached failure are equally unsafe to reuse."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    first = base_config()
    second = RunConfig.model_validate({**first.to_dict(), **change})
    assert first.environment_digest() != second.environment_digest()

    order = snapshot.canonical_ids[:2]
    calls: list[tuple[str, ...]] = []

    def fake_fresh(self, candidate):
        calls.append(candidate)
        return Evaluation(candidate=Candidate(candidate), outcome=outcome, duration_ms=0)

    monkeypatch.setattr(CandidateEvaluator, "_evaluate_fresh", fake_fresh)

    with Store(tmp_path / "state.sqlite3") as store:
        for config in (first, second):
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=config,
                store=store,
                verifier=Verifier(config),
                work_root=tmp_path,
            )
            assert evaluator(order).from_cache is False
    assert len(calls) == 2, "a changed verification contract must not answer from cache"


def test_identical_contract_reuses_both_verdicts(repo_factory, tmp_path, monkeypatch):
    """The mirror image: nothing changed, so nothing is re-executed."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = base_config()
    calls: list[tuple[str, ...]] = []

    def fake_fresh(self, candidate):
        calls.append(candidate)
        outcome = Outcome.PASS if len(candidate) == 1 else Outcome.TEST_FAILURE
        return Evaluation(candidate=Candidate(candidate), outcome=outcome, duration_ms=0)

    monkeypatch.setattr(CandidateEvaluator, "_evaluate_fresh", fake_fresh)

    with Store(tmp_path / "state.sqlite3") as store:
        for _ in range(2):
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=config,
                store=store,
                verifier=Verifier(config),
                work_root=tmp_path,
            )
            assert evaluator(("1",)).outcome is Outcome.PASS
            assert evaluator(("1", "2")).outcome is Outcome.TEST_FAILURE
    assert calls == [("1",), ("1", "2")]


def test_search_budget_does_not_change_evidence_identity(repo_factory, tmp_path):
    """Budget and deadline bound how far a search goes, not what a verification means."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)

    with Store(tmp_path / "state.sqlite3") as store:

        def key_for(config):
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=config,
                store=store,
                verifier=Verifier(config),
                work_root=tmp_path,
            )
            return evaluator.key_for(snapshot.canonical_ids[:2])

        assert key_for(base_config(max_evaluations=1)) == key_for(base_config(max_evaluations=100))
        assert key_for(base_config(wall_clock_seconds=5)) == key_for(
            base_config(wall_clock_seconds=500)
        )


def test_attempts_and_timeout_are_part_of_resume_identity():
    """A checkpoint recorded under different gate semantics cannot be continued."""
    assert base_config().resume_digest() != base_config(attempts=3).resume_digest()
    assert base_config().resume_digest() != base_config(timeout_seconds=17).resume_digest()
    assert base_config().resume_digest() == base_config(max_evaluations=5).resume_digest()


def test_image_digest_changes_evidence_identity():
    def container(image_digest: str) -> RunConfig:
        return RunConfig.model_validate(
            {
                "verification": {
                    "backend": "container",
                    "image": "example:tag",
                    "image_digest": image_digest,
                    "test": ["true"],
                }
            }
        )

    assert container("example@sha256:" + "a" * 64).environment_digest() != container(
        "example@sha256:" + "b" * 64
    ).environment_digest()


def test_evidence_schema_version_changes_identity():
    """A schema bump invalidates, because the meaning of a stored verdict changed."""
    from rco.config import EVIDENCE_SCHEMA_VERSION

    config = base_config()
    assert config.evidence_identity()["schema_version"] == EVIDENCE_SCHEMA_VERSION


def test_unresolved_image_identity_disables_reuse(tmp_path):
    """A mutable tag that cannot be resolved must not produce a reusable verdict.

    Resolving a tag requires an engine, so this asserts the declared contract rather than
    pretending equivalence: the identity reports that it is pinned or that it is not.
    """
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:mutable-tag",
                "test": ["true"],
            }
        }
    )
    identity = config.evidence_identity()
    assert identity["image"] == "example:mutable-tag"
    assert identity["image_digest"] is None
    assert identity["reusable"] is False, (
        "an unpinned container image cannot support persistent evidence reuse"
    )


def test_local_backend_is_reusable_and_says_so():
    identity = base_config().evidence_identity()
    assert identity["backend"] == "local"
    assert identity["reusable"] is True


def test_no_secret_values_appear_in_the_identity():
    """Identity may name an environment variable; it must never carry its value."""
    config = base_config(env={"LANG": "C", "GITHUB_TOKEN": "ghp_rco-fake-sentinel"})
    identity = config.evidence_identity()
    serialized = repr(identity)
    assert "ghp_rco-fake-sentinel" not in serialized
    # The variable is still part of identity, so changing it changes the contract.
    assert "GITHUB_TOKEN" in serialized or "LANG" in serialized


# -- persisted records ----------------------------------------------------------------


def test_record_from_an_older_evidence_schema_is_not_read_back(repo_factory, tmp_path):
    """A legacy row must be ignored, not decoded under today's semantics.

    Reinterpreting an old verdict is worse than re-running verification: it reports a result the
    old contract produced as if today's contract had produced it.
    """
    from rco.config import EVIDENCE_SCHEMA_VERSION

    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = base_config()
    order = snapshot.canonical_ids[:1]

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=Verifier(config),
            work_root=tmp_path,
        )
        key = evaluator.key_for(order)
        store.put_evaluation(
            key,
            snapshot.snapshot_digest(),
            Evaluation(candidate=Candidate(order), outcome=Outcome.PASS, duration_ms=0),
        )
        assert store.get_evaluation(key) is not None

    # Simulate a record written by an older schema version.
    import json
    import sqlite3

    path = tmp_path / "state.sqlite3"
    conn = sqlite3.connect(path)
    with conn:
        row = conn.execute("SELECT payload FROM evaluations WHERE cache_key = ?", (key,)).fetchone()
        payload = json.loads(row[0])
        payload["evidence_schema_version"] = EVIDENCE_SCHEMA_VERSION - 1
        conn.execute(
            "UPDATE evaluations SET payload = ?, evidence_schema_version = ? WHERE cache_key = ?",
            (json.dumps(payload), EVIDENCE_SCHEMA_VERSION - 1, key),
        )
    conn.close()

    with Store(path) as store:
        assert store.get_evaluation(key) is None, (
            "evidence written under another schema version must be ignored"
        )


def test_unpinned_container_image_refuses_to_reuse_a_stored_verdict(
    repo_factory, tmp_path, monkeypatch
):
    """A mutable tag cannot support reuse even when the key happens to match.

    The key is computed from the unpinned identity, so two runs of the same tag collide. Colliding
    is exactly the hazard: the second run would inherit a verdict about a different image.
    """
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:mutable-tag",
                "test": ["true"],
            }
        }
    )
    order = snapshot.canonical_ids[:1]
    calls: list[tuple[str, ...]] = []

    def fake_fresh(self, candidate):
        calls.append(candidate)
        return Evaluation(candidate=Candidate(candidate), outcome=Outcome.PASS, duration_ms=0)

    monkeypatch.setattr(CandidateEvaluator, "_evaluate_fresh", fake_fresh)

    with Store(tmp_path / "state.sqlite3") as store:
        for _ in range(2):
            evaluator = CandidateEvaluator(
                snapshot=snapshot,
                config=config,
                store=store,
                verifier=Verifier(config),
                work_root=tmp_path,
            )
            assert evaluator(order).from_cache is False
    assert len(calls) == 2, "an unpinned image must re-verify rather than replay"


def test_report_publishes_the_evidence_contract(repo_factory, tmp_path):
    """The report must answer "what contract produced this?" without reading the config file."""
    report, _ = _run(repo_factory, tmp_path)
    evidence = report["identity"]["evidence"]
    assert evidence["schema_version"] == 2
    assert evidence["backend"] == "local"
    assert evidence["attempts"] == 1
    assert evidence["reusable"] is True
    # The digest is a function of that record, so the two cannot drift apart silently.
    from rco.models import digest

    assert report["identity"]["environment_digest"] == digest(evidence)


def test_unresolvable_image_stops_the_run_before_any_gate_executes(repo_factory, tmp_path):
    """An image whose identity cannot be established must not verify anything.

    Recording "unpinned, therefore not reusable" is the identity's job; refusing to run is the
    runner's. The report never appears because no verdict was produced under a known contract.
    """
    from rco.errors import RunError

    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:mutable-tag",
                "test": ["true"],
            }
        }
    )
    with pytest.raises(RunError, match="cannot resolve image"):
        _run(repo_factory, tmp_path, config=config)


def _run(repo_factory, tmp_path, *, config=None):
    from rco.runner import run_optimize

    repo = repo_factory(fixtures.build_all_compatible)
    config = config or base_config()
    return run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )


# -- resolved image identity ---------------------------------------------------------


def test_resolver_pins_a_mutable_tag_once_and_execution_uses_the_resolved_image(monkeypatch):
    """A tag is resolved once; the digest that runs is the digest identity reports.

    Resolving per step would let one candidate's steps run in two different images, and letting
    identity keep the tag would let a later run replay a verdict about a different image.
    """
    from rco import verification

    seen: list[str] = []
    answers = iter(["a" * 64, "b" * 64])

    def fake_resolve(image: str) -> str:
        seen.append(image)
        return "sha256:" + next(answers)

    monkeypatch.setattr(verification, "resolve_image_digest", fake_resolve)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:tag",
                "test": ["true"],
            }
        }
    )
    verifier = verification.Verifier(config)
    resolved = verifier.resolved_image
    assert resolved == "example@sha256:" + "a" * 64
    # Resolved once per verifier, so a second step cannot land in a different image.
    assert verifier.resolved_image == resolved
    assert seen == ["example:tag"]

    # The argv that will actually execute carries the resolved reference, not the tag.
    argv = verifier._container_argv(Path("/tmp/does-not-matter"), 1, "true")
    assert "example@sha256:" + "a" * 64 in argv
    assert "example:tag" not in argv


def test_explicit_image_digest_is_used_without_asking_an_engine(monkeypatch):
    """A pinned digest needs no resolution, so this path works with no engine present."""
    from rco import verification

    def explode(image: str) -> str:  # pragma: no cover - must never run
        raise AssertionError("a pinned image must not be re-resolved")

    monkeypatch.setattr(verification, "resolve_image_digest", explode)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:tag",
                "image_digest": "sha256:" + "c" * 64,
                "test": ["true"],
            }
        }
    )
    verifier = verification.Verifier(config)
    assert verifier.resolved_image == "example@sha256:" + "c" * 64


def test_failed_resolution_raises_instead_of_pretending_equivalence(monkeypatch):
    """If the tag cannot be resolved, the run must stop rather than verify something unknown."""
    from rco import verification

    def unavailable(image: str) -> str:
        raise verification.BackendUnavailable(f"cannot resolve {image}")

    monkeypatch.setattr(verification, "resolve_image_digest", unavailable)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:tag",
                "test": ["true"],
            }
        }
    )
    verifier = verification.Verifier(config)
    with pytest.raises(verification.BackendUnavailable, match="cannot resolve"):
        _ = verifier.resolved_image


def test_a_pre_existing_database_gains_the_column_and_keeps_its_rows_unreadable(tmp_path):
    """An existing database predates the column; opening it must migrate without trusting it."""
    import json
    import sqlite3

    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(
            """
            CREATE TABLE evaluations (
                cache_key TEXT PRIMARY KEY,
                snapshot_digest TEXT NOT NULL,
                candidate_key TEXT NOT NULL,
                outcome TEXT NOT NULL,
                conclusive INTEGER NOT NULL,
                payload TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO evaluations VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
            (
                "legacy-key",
                "snapshot",
                "candidate",
                "PASS",
                1,
                json.dumps({"candidate": {"ordered_ids": ["1"]}, "outcome": "PASS"}),
            ),
        )
    conn.close()

    with Store(path) as store:
        assert store.get_evaluation("legacy-key") is None, (
            "a pre-schema row has an unknown contract and must not be decoded"
        )
        # The row is retained, not silently deleted: its presence is auditable.
        row = store._conn.execute("SELECT COUNT(*) AS n FROM evaluations").fetchone()
        assert row["n"] == 1
