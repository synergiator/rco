"""Execution hardening: trust boundary, environment allowlist, containers and safe Git.

Local execution assumes trusted PRs. Remote provider snapshots are untrusted input, so the local
backend refuses to execute their gates without an explicit opt-in (or a container backend). The
runtime environment is allowlisted so ambient provider tokens, SSH agents, cloud credentials and
container daemons never reach candidate code, container argv applies the isolation flags, and
Git plumbing disables host hooks/filters while running on untrusted trees.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from rco import git_ops, runner
from rco.config import RunConfig
from rco.errors import RunError
from rco.models import Outcome
from rco.verification import Verifier
from tests import fixtures


def local_config(*, test: list[str] | None = None, **verification) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": test or ["true"],
                **verification,
            },
            "optimization": {"workers": 1, "max_evaluations": 40},
        }
    )


def container_config() -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "image_digest": "sha256:" + "a" * 64,
                "test": ["true"],
            }
        }
    )


def github_config(**verification) -> RunConfig:
    return RunConfig.model_validate(
        {
            "repository": {"provider": "github"},
            "verification": {
                "backend": "local",
                "test": ["true"],
                **verification,
            },
            "optimization": {"workers": 1, "max_evaluations": 40},
        }
    )


# -- environment allowlist -------------------------------------------------------------


AMBIENT_SECRETS = [
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "AWS_SECRET_ACCESS_KEY",
    "AZURE_CLIENT_SECRET",
    "SSH_AUTH_SOCK",
    "DOCKER_HOST",
    "GOOGLE_APPLICATION_CREDENTIALS",
]


@pytest.mark.parametrize("name", AMBIENT_SECRETS)
def test_local_gate_does_not_inherit_ambient_secrets(tmp_path, monkeypatch, name):
    monkeypatch.setenv(name, "rco-fake-sentinel-not-a-real-secret")
    code = f"import os; raise SystemExit(int({name!r} in os.environ))"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    result = Verifier(local_config(test=[command])).verify(tmp_path)
    assert result.outcome is Outcome.PASS


def test_local_gate_environment_is_an_allowlist(tmp_path, monkeypatch):
    """Anything not explicitly allowlisted is dropped, including HOME and PYTHONPATH."""
    for name in (*AMBIENT_SECRETS, "HOME", "PYTHONPATH", "RCO_UNLISTED_SENTINEL"):
        monkeypatch.setenv(name, "sentinel-value")
    monkeypatch.setenv("RCO_DECLARED_SAFE", "declared-value")
    code = (
        "import os, sys\n"
        "forbidden = ['GH_TOKEN', 'GITHUB_TOKEN', 'AWS_SECRET_ACCESS_KEY', "
        "'AZURE_CLIENT_SECRET', 'SSH_AUTH_SOCK', 'DOCKER_HOST', "
        "'GOOGLE_APPLICATION_CREDENTIALS', 'HOME', 'PYTHONPATH', 'RCO_UNLISTED_SENTINEL']\n"
        "present = [name for name in forbidden if name in os.environ]\n"
        "ok = not present and os.environ.get('CI') == '1' "
        "and 'PATH' in os.environ and os.environ.get('RCO_DECLARED_SAFE') == 'declared-value'\n"
        "raise SystemExit(0 if ok else 1)\n"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    cfg = local_config(test=[command], env={"RCO_DECLARED_SAFE": "declared-value"})
    result = Verifier(cfg).verify(tmp_path)
    assert result.outcome is Outcome.PASS


def test_secret_named_configured_env_is_redacted_from_logs(tmp_path):
    sentinel = "rco-configured-secret-sentinel"
    code = "import os; print(os.environ['RCO_TEST_TOKEN']); raise SystemExit(1)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
    cfg = local_config(test=[command], env={"RCO_TEST_TOKEN": sentinel})
    result = Verifier(cfg).verify(tmp_path)
    assert result.outcome is Outcome.TEST_FAILURE
    assert sentinel not in result.steps[0].log_tail
    assert "***" in result.steps[0].log_tail


# -- trust boundary --------------------------------------------------------------------


def test_remote_local_execution_is_refused_before_any_gate(tmp_path, monkeypatch):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo.path)
    cfg = github_config()
    monkeypatch.setattr(runner, "_snapshot_through_provider", lambda *a, **k: snapshot)
    calls: list[Path] = []

    def forbidden(self, path):
        calls.append(path)
        raise AssertionError("untrusted remote gate executed locally without explicit trust")

    monkeypatch.setattr(runner.Verifier, "verify", forbidden)
    output = tmp_path / "out"
    with pytest.raises(RunError) as excinfo:
        runner.run_optimize(
            repo_path=str(repo.path),
            base_ref="main",
            config=cfg,
            config_path=None,
            output_dir=output,
        )
    message = str(excinfo.value).lower()
    assert any(word in message for word in ("trust", "local", "sandbox", "container"))
    assert calls == []
    assert not (output / "report.json").exists()


def test_untrusted_local_opt_in_allows_remote_snapshot(tmp_path, monkeypatch):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo.path)
    cfg = github_config(allow_untrusted_local=True)
    monkeypatch.setattr(runner, "_snapshot_through_provider", lambda *a, **k: snapshot)
    report, _ = runner.run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=cfg,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["repository"]["provider"] == "github"
    assert report["release_candidate"]["verified"] is True


def test_untrusted_local_opt_in_refuses_secret_named_configured_env(tmp_path, monkeypatch):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo.path)
    cfg = github_config(allow_untrusted_local=True, env={"GITHUB_TOKEN": "sentinel"})
    monkeypatch.setattr(runner, "_snapshot_through_provider", lambda *a, **k: snapshot)

    def forbidden(self, path):
        raise AssertionError("a gate must not run with a credential in untrusted mode")

    monkeypatch.setattr(runner.Verifier, "verify", forbidden)
    with pytest.raises(RunError, match="secret|credential|token"):
        runner.run_optimize(
            repo_path=str(repo.path),
            base_ref="main",
            config=cfg,
            config_path=None,
            output_dir=tmp_path / "out",
        )


def test_verifier_refuses_untrusted_local_execution_directly(tmp_path):
    cfg = github_config()
    with pytest.raises(ValueError, match="trust|allow_untrusted_local|container"):
        Verifier(cfg)


def test_inspect_reports_untrusted_local_blocking(tmp_path, monkeypatch):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo.path)
    monkeypatch.setattr(runner, "_snapshot_through_provider", lambda *a, **k: snapshot)
    blocked = runner.inspect_repository(str(repo.path), "main", github_config())
    assert blocked["ready"] is False
    assert any(
        any(word in item.lower() for word in ("trust", "allow_untrusted_local", "container"))
        for item in blocked["blocking"]
    )
    opted_in = runner.inspect_repository(
        str(repo.path), "main", github_config(allow_untrusted_local=True)
    )
    assert opted_in["ready"] is True


# -- container argv and engine environment ---------------------------------------------


def test_container_argv_is_hardened(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fake-sensitive-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/ssh-agent-socket")
    cfg = container_config()
    worktree = tmp_path / "worktree"
    argv = Verifier(cfg)._container_argv(worktree, 1, "true")
    joined = " ".join(argv)

    assert "--network" in argv and argv[argv.index("--network") + 1] == "none"
    assert "--cap-drop" in argv and argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "no-new-privileges" in joined
    assert "--memory" in argv and "--cpus" in argv and "--pids-limit" in argv
    assert "--privileged" not in argv
    assert "--device" not in argv
    assert argv[argv.index("--user") + 1].split(":")[0] != "0"
    assert "fake-sensitive-token" not in joined
    assert "/var/run/docker.sock" not in joined
    assert "/tmp/ssh-agent-socket" not in joined
    home = str(Path(os.path.expanduser("~")).resolve())
    assert not any(arg.split(":")[0] == home for arg in argv)
    mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--volume"]
    assert mounts == [f"{worktree.resolve()}:/workspace"]
    assert "--tmpfs" in argv
    assert "CI=1" in argv
    assert "PYTHONDONTWRITEBYTECODE=1" in argv


def test_container_argv_never_uses_root_even_when_host_is_root(tmp_path, monkeypatch):
    monkeypatch.setattr("rco.verification.os.getuid", lambda: 0)
    monkeypatch.setattr("rco.verification.os.getgid", lambda: 0)
    argv = Verifier(container_config())._container_argv(tmp_path, 1, "true")
    assert argv[argv.index("--user") + 1].split(":")[0] != "0"


def test_container_engine_process_does_not_inherit_ambient_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fake-sensitive-token")
    monkeypatch.setattr("rco.verification.backend_available", lambda cfg: True)
    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = list(argv)
        seen["env"] = kwargs.get("env")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("rco.verification.subprocess.run", fake_run)
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.PASS
    env = seen["env"]
    assert isinstance(env, dict)
    assert "GH_TOKEN" not in env
    assert "SSH_AUTH_SOCK" not in env
    assert "PATH" in env


# -- safe Git config and hooks ---------------------------------------------------------


def test_host_git_hook_and_fsmonitor_are_not_executed(tmp_path, monkeypatch):
    repo = fixtures._init(tmp_path / "repo")
    (repo.path / "base.txt").write_text("base\n", encoding="utf-8")
    git_ops.run_git(["add", "-A"], repo.path)
    git_ops.run_git(["commit", "-q", "-m", "base"], repo.path)

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    hook_marker = tmp_path / "hook-executed"
    hook = hooks / "post-checkout"
    hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(hook_marker))}\n")
    hook.chmod(0o755)
    git_ops.run_git(["config", "core.hooksPath", str(hooks)], repo.path)

    fsmonitor_marker = tmp_path / "fsmonitor-executed"
    fsmonitor = tmp_path / "fsmonitor.sh"
    fsmonitor.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(fsmonitor_marker))}\nexit 0\n")
    fsmonitor.chmod(0o755)
    git_ops.run_git(["config", "core.fsmonitor", str(fsmonitor)], repo.path)

    # A hostile user-level global config must not apply either.
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    global_hook_marker = tmp_path / "global-hook-executed"
    global_hook = hooks / "post-checkout-global"
    global_hook.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(global_hook_marker))}\n")
    global_hook.chmod(0o755)
    (fake_home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {hooks}\n\tfsmonitor = {fsmonitor}\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(fake_home))

    base = git_ops.resolve_commit(repo.path, "main")
    worktree = tmp_path / "work"
    try:
        git_ops.create_worktree(repo.path, base, worktree)
        assert (worktree / "base.txt").read_text(encoding="utf-8") == "base\n"
        assert not hook_marker.exists()
        assert not fsmonitor_marker.exists()
        assert not global_hook_marker.exists()
    finally:
        if worktree.exists():
            git_ops.remove_worktree(repo.path, worktree)


def test_git_plumbing_ignores_host_global_config(tmp_path, monkeypatch):
    """Candidate-controlled config cannot bring back a host-level hook or credential helper."""
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    marker = tmp_path / "marker"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    (fake_home / ".gitconfig").write_text(
        "[core]\n\tfsmonitor = /bin/sh -c 'touch " + str(marker) + "'\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(fake_home))
    snapshot = git_ops.snapshot_local(repo.path)
    assert snapshot.canonical_ids == ("1", "2", "3")
    assert not marker.exists()


# -- container ownership and cleanup ---------------------------------------------------


def _install_fake_engine(monkeypatch, *, timeout: bool, cleanup_rc: int = 0):
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), dict(kwargs)))
        if len(argv) > 1 and argv[1] == "run":
            if timeout:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(
            argv, cleanup_rc, "", "cleanup refused" if cleanup_rc else ""
        )

    monkeypatch.setattr("rco.verification.backend_available", lambda cfg: True)
    monkeypatch.setattr("rco.verification.subprocess.run", fake_run)
    return calls


def test_container_name_is_unique_per_run_and_gate(tmp_path, monkeypatch):
    monkeypatch.setattr("rco.verification.backend_available", lambda cfg: True)
    worktree = tmp_path / "worktree"
    first = Verifier(container_config())._container_argv(worktree, 1, "true")
    second = Verifier(container_config())._container_argv(worktree, 1, "true")
    first_name = first[first.index("--name") + 1]
    second_name = second[second.index("--name") + 1]
    assert first_name != second_name
    assert first_name.startswith("rco-")
    assert len(first_name) <= 63

    cfg = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "image_digest": "sha256:" + "a" * 64,
                "setup": ["true"],
                "test": ["true"],
            }
        }
    )
    # Drive both gates at index 1 so category is what keeps them distinct.
    verifier = Verifier(cfg)
    seen: list[str] = []

    def fake_run(argv, **kwargs):
        if len(argv) > 1 and argv[1] == "run":
            seen.append(argv[argv.index("--name") + 1])
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("rco.verification.subprocess.run", fake_run)
    assert verifier.verify(tmp_path / "wt").outcome is Outcome.PASS
    assert len(seen) == 2
    assert seen[0] != seen[1]


def test_timed_out_container_cleanup_targets_only_owned_name(tmp_path, monkeypatch):
    calls = _install_fake_engine(monkeypatch, timeout=True)
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.TIMEOUT
    run_argv = calls[0][0]
    owned = run_argv[run_argv.index("--name") + 1]
    cleanup = calls[1:]
    assert cleanup, "timeout must trigger cleanup"
    actions = set()
    for argv, kwargs in cleanup:
        actions.add(argv[1])
        assert argv[-1] == owned, "cleanup must target only the container this run created"
        assert [arg for arg in argv if arg.startswith("rco-")] == [owned]
        assert kwargs.get("timeout") is not None
        assert kwargs["timeout"] <= 10
    assert {"stop", "rm"} <= actions


def test_cleanup_failure_is_surfaced_without_overwriting_timeout(tmp_path, monkeypatch):
    calls = _install_fake_engine(monkeypatch, timeout=True, cleanup_rc=1)
    result = Verifier(container_config()).verify(tmp_path)
    assert result.outcome is Outcome.TIMEOUT
    assert len(calls) > 1
    step = result.steps[0]
    assert step.timed_out is True
    assert step.warnings
    assert any("cleanup" in warning for warning in step.warnings)
    assert "cleanup warning" in step.log_tail
    assert "cleanup warning" in result.detail


def test_exception_cleans_up_owned_container_and_propagates(tmp_path, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if len(argv) > 1 and argv[1] == "run":
            raise RuntimeError("cancelled by caller")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("rco.verification.backend_available", lambda cfg: True)
    monkeypatch.setattr("rco.verification.subprocess.run", fake_run)
    with pytest.raises(RuntimeError, match="cancelled by caller"):
        Verifier(container_config()).verify(tmp_path)
    owned = calls[0][calls[0].index("--name") + 1]
    assert len(calls) > 1
    assert all(owned in argv for argv in calls[1:])
