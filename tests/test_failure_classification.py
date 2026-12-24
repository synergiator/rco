"""Only positive, candidate-specific evidence may produce a conclusive failure.

A conclusive failure is a licence to prove something: it feeds the no-good derivation and the
certified bound. So the classification must err toward "cannot tell". Three things that are not
conclusive evidence about a candidate:

* A ``git merge`` that exited non-zero. Only an unmerged index (or equivalent positive Git
  evidence) says the *trees* conflicted. A missing object, a permission error, a full disk or a
  rejected hook exits non-zero too, and none of them says anything about the candidate.
* A subprocess killed by a signal. Exit -9 or -15 is the environment removing the process, not the
  candidate failing its gates.
* A command that *returned* 124. RCO's timeout state is its own; a gate choosing the same number
  as an exit status is a failing test, not a timeout.

These tests drive the real evaluator and verifier over real temporary Git repositories.
"""

from __future__ import annotations

import subprocess

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome
from rco.optimization import Relations, compute_bound, search
from rco.runner import CandidateEvaluator
from rco.solver import FailureObservation
from rco.store import Store
from rco.verification import Verifier
from tests import fixtures
from tests.independent_oracle import Oracle, snapshot_of

#: Outcomes that may never be treated as proof of infeasibility.
NON_CONCLUSIVE = {
    Outcome.TIMEOUT,
    Outcome.INFRASTRUCTURE_FAILURE,
    Outcome.FLAKY,
    Outcome.UNRESOLVED,
}


def config(test: str = "true", **overrides) -> RunConfig:
    verification = {"backend": "local", "test": [test], **overrides}
    return RunConfig.model_validate({"verification": verification})


# -- git integration -------------------------------------------------------------------


def test_real_conflict_is_a_conclusive_merge_conflict(repo_factory, tmp_path):
    """Positive evidence: Git reports unmerged paths, so the outcome is MERGE_CONFLICT."""
    repo = repo_factory(fixtures.build_textual_conflict)
    snapshot = git_ops.snapshot_local(repo.path)
    cfg = config()

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=cfg,
            store=store,
            verifier=Verifier(cfg),
            work_root=tmp_path / "work",
        )
        result = evaluator(("1", "2"))

    assert result.outcome is Outcome.MERGE_CONFLICT
    assert result.conclusive_failure is True
    conflict_files = result.merge_states[-1]["conflict_files"]
    assert conflict_files, "a conclusive conflict must name the unmerged paths"


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: bad object HEAD",
        "error: unable to create file: Permission denied",
        "fatal: write error: No space left on device",
        "error: hook declined the merge",
        "fatal: unable to read tree 0000",
        "fatal: ambiguous argument 'deadbeef'",
    ],
)
def test_non_conflict_merge_error_is_not_conclusive(
    repo_factory, tmp_path, monkeypatch, stderr
):
    """A non-zero merge without unmerged entries proves nothing about the candidate."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    real = git_ops.run_git

    def fake(args, cwd, **kwargs):
        if args[0] == "merge" and "--no-ff" in args:
            return subprocess.CompletedProcess(args, 128, "", stderr)
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", fake)
    cfg = config()

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=cfg,
            store=store,
            verifier=Verifier(cfg),
            work_root=tmp_path / "work",
        )
        result = evaluator(("1",))

    assert result.outcome is not Outcome.MERGE_CONFLICT
    assert result.conclusive_failure is False
    assert result.outcome is Outcome.INFRASTRUCTURE_FAILURE
    assert stderr.split()[0] in result.detail or "merge" in result.detail


@pytest.mark.parametrize("failure", ["signal", "timeout"])
def test_interrupted_merge_is_infrastructure_and_not_conclusive(
    repo_factory, tmp_path, monkeypatch, failure
):
    """A timeout, cancellation or signal during merge must never look like a conflict."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    real = git_ops.run_git

    def fake(args, cwd, **kwargs):
        if args[0] == "merge" and "--no-ff" in args:
            if failure == "timeout":
                raise git_ops.GitInterrupted("git merge timed out")
            return subprocess.CompletedProcess(args, -15, "", "terminated")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", fake)
    cfg = config()
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot, config=cfg, store=store,
            verifier=Verifier(cfg), work_root=tmp_path / "work",
        )
        result = evaluator(("1",))
    assert result.outcome is Outcome.INFRASTRUCTURE_FAILURE
    assert result.conclusive_failure is False
    assert result.merge_states[-1]["conflict_files"] == []


def test_git_merge_failure_keeps_raw_return_code(repo_factory, tmp_path, monkeypatch):
    """The diagnostic must carry the return code, so a human can tell what actually happened."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    real = git_ops.run_git

    def fake(args, cwd, **kwargs):
        if args[0] == "merge" and "--no-ff" in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", fake)
    cfg = config()

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=cfg,
            store=store,
            verifier=Verifier(cfg),
            work_root=tmp_path / "work",
        )
        result = evaluator(("1",))

    assert "128" in result.detail or "bad object" in result.detail


# -- verifier classification -----------------------------------------------------------


def test_ordinary_test_failure_stays_conclusive(tmp_path):
    result = Verifier(config("exit 1")).verify(tmp_path)
    assert result.outcome is Outcome.TEST_FAILURE
    assert result.outcome in {Outcome.TEST_FAILURE, Outcome.BUILD_FAILURE, Outcome.MERGE_CONFLICT}


def test_explicit_exit_124_is_a_failing_test_not_a_timeout(tmp_path):
    """A command that *returns* 124 is not the verifier's timeout state."""
    result = Verifier(config("exit 124")).verify(tmp_path)
    assert result.outcome is Outcome.TEST_FAILURE


def test_signal_termination_is_inconclusive(tmp_path):
    """A process removed by a signal says nothing about the candidate."""
    result = Verifier(config("kill -9 $$")).verify(tmp_path)
    assert result.steps[0].exit_code == -9
    assert result.outcome in NON_CONCLUSIVE
    assert result.outcome is not Outcome.PASS


@pytest.mark.parametrize("returncode", [-9, -15, -6])
def test_negative_return_codes_are_inconclusive(tmp_path, returncode):
    result = Verifier(config(f"kill -{abs(returncode)} $$")).verify(tmp_path)
    assert result.steps[0].exit_code == returncode
    assert result.outcome in NON_CONCLUSIVE


def test_infrastructure_failure_cannot_constrain_the_certified_bound(tmp_path):
    """The end that justifies all this: an inconclusive outcome must leave the bound open."""
    snapshot = snapshot_of(["1", "2", "3"])
    oracle = Oracle(
        passing=[("1", "2"), ("1",)],
        unknown={("1", "2", "3"): Outcome.INFRASTRUCTURE_FAILURE},
    )
    cfg = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {"mode": "budgeted", "max_evaluations": 200, "workers": 1},
        }
    )
    result = search(snapshot.canonical_ids, snapshot=snapshot, config=cfg, evaluate=oracle)
    assert result.status.value != "INFEASIBLE"
    assert result.upper_bound == 3, "an unresolved larger set keeps the upper bound open"


def test_failure_observation_conclusiveness_follows_the_classification():
    """Only a conclusive outcome becomes a provable no-good."""
    snapshot = snapshot_of(["1", "2"])
    cfg = RunConfig.model_validate(
        {
            "optimization": {
                "mode": "budgeted",
                "max_evaluations": 50,
                "workers": 1,
                "solver": {"enabled": True},
            }
        }
    )
    observations = [
        FailureObservation(ordered_ids=("1", "2"), conclusive=False),
        FailureObservation(ordered_ids=("1",), conclusive=False),
    ]
    bound = compute_bound(
        snapshot.canonical_ids,
        Relations(),
        config=cfg,
        observations=observations,
        canonical=snapshot.canonical_ids,
    )
    assert bound.value == 2, "inconclusive observations must not lower the bound"
    assert bound.certified_constraint_count == 0


# -- container and engine classification -----------------------------------------------



def container_config(test: str = "true") -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "example:tag",
                "image_digest": "sha256:" + "a" * 64,
                "test": [test],
            }
        }
    )


@pytest.mark.parametrize(
    "code",
    [125, 126, 127, 137, 143],
)
def test_ambiguous_engine_exit_is_never_a_candidate_failure(tmp_path, monkeypatch, code):
    """125/126/127 are shell/engine-reserved; 137/143 are 128+signal. None is a verdict."""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], code, "", "engine said no"),
    )
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome in NON_CONCLUSIVE
    assert result.outcome is not Outcome.PASS
    assert str(code) in result.detail
    assert "engine said no" not in result.detail  # the reason is ours, bounded


def test_exit_137_records_that_oom_cannot_be_confirmed(tmp_path, monkeypatch):
    """``--rm`` removes the container, so the engine cannot be asked whether it was OOM."""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 137, "", "killed"),
    )
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.UNRESOLVED
    assert "OOM" in result.detail and "indistinguishable" in result.detail


@pytest.mark.parametrize("stderr", ["3 failed", "looks fine", ""])
def test_ordinary_container_test_failure_is_still_conclusive(tmp_path, monkeypatch, stderr):
    """An exit the engine does not reserve is the gate's own verdict, whatever stderr says."""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 3, "", stderr),
    )
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.TEST_FAILURE


def test_container_provisioning_stderr_is_infrastructure_and_carries_no_verdict(
    tmp_path, monkeypatch
):
    """Provisioning markers can only make a failure inconclusive, never conclusive."""
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"
        ),
    )
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.INFRASTRUCTURE_FAILURE
    assert result.outcome not in {Outcome.BUILD_FAILURE, Outcome.TEST_FAILURE}


def test_free_text_never_makes_a_failure_conclusive(tmp_path):
    """A gate whose stderr says "killed" but exits 1 is still a failing test, not a signal."""
    result = Verifier(config("echo 'killed' >&2; exit 1")).verify(tmp_path)
    assert result.outcome is Outcome.TEST_FAILURE


def test_exit_125_is_only_engine_ambiguous_on_the_container_backend(tmp_path):
    """On the local backend 125 is a gate's own exit status, not an engine error."""
    local = Verifier(config("exit 125")).verify(tmp_path)
    assert local.outcome is Outcome.TEST_FAILURE


def test_exit_126_and_127_are_infrastructure_on_both_backends(tmp_path):
    for code in (126, 127):
        local = Verifier(config(f"exit {code}")).verify(tmp_path)
        assert local.outcome is Outcome.INFRASTRUCTURE_FAILURE, code


def test_a_gate_that_cannot_start_is_infrastructure_and_carries_the_error(tmp_path, monkeypatch):
    """A missing executable or a failed spawn is not a candidate failure."""

    def explode(*args, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(subprocess, "run", explode)
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.INFRASTRUCTURE_FAILURE
    assert result.steps and result.steps[0].start_failed is True
    assert "docker" in result.steps[0].log_tail


def test_a_timed_out_step_records_no_exit_code_and_the_timeout_flag(tmp_path):
    """The timeout is recorded by the verifier's timer, not inferred from an exit status."""

    result = Verifier(config("sleep 5", timeout_seconds=1)).verify(tmp_path)
    assert result.outcome is Outcome.TIMEOUT
    step = result.steps[0]
    assert step.timed_out is True
    assert step.exit_code is None, "a timed-out step never returned a status of its own"
    assert step.start_failed is False


def test_timeout_and_start_failure_survive_the_serialization_round_trip(tmp_path):
    """A stored verdict must not lose how the step ended."""
    from rco.store import evaluation_from_dict

    timed_out = Verifier(config("sleep 5", timeout_seconds=1)).verify(tmp_path)
    payload = {
        "candidate": {"ordered_ids": []},
        "outcome": str(timed_out.outcome),
        "steps": [step.to_dict() for step in timed_out.steps],
    }
    restored = evaluation_from_dict(payload)
    assert restored.outcome is Outcome.TIMEOUT
    assert restored.steps[0].timed_out is True
    assert restored.steps[0].exit_code is None


def test_an_old_record_with_exit_124_is_not_replayed_under_the_new_convention(tmp_path):
    """Per deserialisation, ``exit_code: 124`` with ``timed_out=False`` would read as TEST_FAILURE.

    That is why the schema version has to stop such a row being read at all: the old convention
    encoded a timeout in the exit code, and the new one does not.
    """
    from rco.config import EVIDENCE_SCHEMA_VERSION
    from rco.models import Candidate, Evaluation, StepResult

    legacy_step = StepResult(
        name="test-1",
        category="test",
        command="true",
        exit_code=124,
        duration_ms=1,
    )
    legacy = Evaluation(
        candidate=Candidate(()),
        outcome=Outcome.TIMEOUT,
        duration_ms=1,
        steps=(legacy_step,),
    )
    assert legacy_step.timed_out is False, "absent flag defaults to False"
    assert Evaluation(
        candidate=Candidate(()),
        outcome=Outcome.TEST_FAILURE,
        duration_ms=0,
    ).conclusive_failure is True

    with Store(tmp_path / "legacy.sqlite3") as store:
        store.put_evaluation("legacy-key", "snap", legacy)
        store._conn.execute(
            "UPDATE evaluations SET evidence_schema_version = ? WHERE cache_key = ?",
            (EVIDENCE_SCHEMA_VERSION - 1, "legacy-key"),
        )
        store._conn.commit()
        assert store.get_evaluation("legacy-key") is None, (
            "a verdict recorded under the old classification must not be replayed"
        )


def test_a_failed_fresh_reverification_reports_its_classification(
    repo_factory, tmp_path, monkeypatch
):
    """``verified: false`` alone cannot be acted on; the report must say why it failed."""
    from dataclasses import replace

    from rco import runner
    from rco.runner import run_optimize

    repo = repo_factory(fixtures.build_all_compatible)
    original = runner._fresh_verification

    def infrastructure_failure(**kwargs):
        return replace(
            original(**kwargs),
            outcome=Outcome.INFRASTRUCTURE_FAILURE,
            detail="test step 1 exited 137: the process was killed by SIGKILL; OOM and external "
            "kill are indistinguishable here",
        )

    monkeypatch.setattr(runner, "_fresh_verification", infrastructure_failure)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config(),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    rc = report["release_candidate"]
    assert rc["verified"] is False
    assert rc["fresh_verification"] is False
    assert rc["outcome"] == str(Outcome.INFRASTRUCTURE_FAILURE)
    assert "OOM" in rc["detail"]
    assert report["exported_ref"] is None


def test_the_raw_merge_exit_status_is_recorded_machine_readably(
    repo_factory, tmp_path, monkeypatch
):
    """A reader must not have to parse the message to tell an engine failure from a conflict."""
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    real = git_ops.run_git

    def fake(args, cwd, **kwargs):
        if args[0] == "merge" and "--no-ff" in args:
            return subprocess.CompletedProcess(args, 128, "", "fatal: bad object")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(git_ops, "run_git", fake)
    cfg = config()

    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=cfg,
            store=store,
            verifier=Verifier(cfg),
            work_root=tmp_path / "work",
        )
        result = evaluator(("1",))

    assert result.outcome is Outcome.INFRASTRUCTURE_FAILURE
    assert result.merge_states[-1]["returncode"] == 128
    assert result.merge_states[-1]["conflict_files"] == []
