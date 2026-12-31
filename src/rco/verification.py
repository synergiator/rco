"""Verification runtime: run declared setup/build/test gates against an integrated worktree.

The gates are configured explicitly (see ``examples/rco.yaml``). Nothing is inferred from the
repository under test, because inference would silently substitute a different meaning of
"verified". Execution happens either directly (``local``) or inside a container
(``container``); the container path mounts the worktree and runs each command with the
declared resource limits and, by default, no network.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rco.config import (
    ALLOWED_RUNTIME_ENV,
    SECRET_ENV_MARKERS,
    Backend,
    RunConfig,
    VerificationConfig,
)
from rco.models import Outcome, StepResult
from rco.profiling import timed

LOG_TAIL_CHARS = 4000
#: Hard cap on bytes kept from each captured stream; older bytes are dropped while draining.
LOG_CAPTURE_LIMIT_BYTES = 4096

#: Bounded helper timeouts: cleanup must never hang or mask the original step outcome.
CLEANUP_TIMEOUT_SECONDS = 10
STOP_GRACE_SECONDS = 1

#: Engine environment allowlist. The container engine process is trusted infrastructure, but it
#: still has no reason to see provider tokens or agent sockets; it needs its binary path and,
#: for rootless setups, its socket.
ENGINE_ENV_ALLOWLIST = ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "TMPDIR")
_SECRET_VALUE = re.compile(r"(?i)secret|token|password|passwd|credential|api_key|auth")


def is_secret_env(name: str) -> bool:
    upper = name.upper()
    return any(marker in upper for marker in SECRET_ENV_MARKERS)


def untrusted_local_refusal(config: RunConfig) -> str | None:
    """Why this configuration may not run untrusted code on the host, or ``None``.

    Local execution assumes trusted PRs. A remote provider yields untrusted code, so the local
    backend is refused unless ``verification.allow_untrusted_local`` is explicitly set; the
    container backend is the isolated option. In untrusted mode secret-named configured
    environment values are refused outright: credentials never belong in candidate execution.
    """

    verification = config.verification
    if config.repository.provider == "local":
        return None
    leaked = sorted(name for name in verification.env if is_secret_env(name))
    if leaked:
        return (
            "untrusted verification refuses secret-named environment variables in "
            f"verification.env: {leaked}; credentials are never passed to candidate execution"
        )
    if verification.backend is Backend.CONTAINER:
        return None
    if not verification.allow_untrusted_local:
        return (
            f"provider {config.repository.provider!r} yields untrusted pull-request code; the "
            "local verification backend runs it on the host and requires explicit trust. Use "
            "verification.backend: container with a pinned image, or opt in with "
            "verification.allow_untrusted_local: true (allowlisted environment, local host "
            "execution)"
        )
    return None


def _allowed_runtime_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ALLOWED_RUNTIME_ENV if key in os.environ}


def _engine_env() -> dict[str, str]:
    return {key: os.environ[key] for key in ENGINE_ENV_ALLOWLIST if key in os.environ}



#: Runs the local shell as a reaping supervisor: on Linux it becomes a child subreaper so
#: orphaned grandchildren are reaped instead of left as zombies, and it survives SIGTERM long
#: enough to reap them (escalating to SIGKILL before the verifier's own SIGKILL). Its
#: stdout/stderr are inherited. The first argument is the escalation delay in seconds.
_LOCAL_STEP_WRAPPER = """
import ctypes, os, signal, subprocess, sys, time
try:
    ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER
except Exception:
    pass
escalate_after = float(sys.argv[1])
state = {"code": None, "terminated": None}

def on_term(*_):
    if state["terminated"] is None:
        state["terminated"] = time.monotonic()

signal.signal(signal.SIGTERM, on_term)
signal.signal(signal.SIGINT, on_term)
child = subprocess.Popen(sys.argv[2:])

def reap():
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True
        if pid == child.pid:
            state["code"] = os.waitstatus_to_exitcode(status)

while True:
    has_children = reap()
    if not has_children:
        break
    if (
        state["terminated"] is not None
        and time.monotonic() - state["terminated"] > escalate_after
    ):
        try:
            listed = open(f"/proc/self/task/{os.getpid()}/children").read().split()
        except Exception:
            listed = []
        for raw in listed:
            try:
                os.kill(int(raw), signal.SIGKILL)
            except ProcessLookupError:
                pass
    time.sleep(0.02)

code = state["code"] if state["code"] is not None else 0
if code < 0:
    sig = -code
    try:
        signal.signal(sig, signal.SIG_DFL)
    except Exception:
        pass
    os.kill(os.getpid(), sig)
sys.exit(code)
"""


def _send_group_signal(process: subprocess.Popen[str], signal_number: int) -> None:
    """Signal the local step's process group, or the direct child on platforms without them."""
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal_number)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        if signal_number == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError:
        pass


def _local_group_exists(process: subprocess.Popen[str]) -> bool:
    if os.name != "posix":
        return process.poll() is None
    try:
        os.killpg(process.pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_local_process(process: subprocess.Popen[str]) -> None:
    """SIGTERM the process group, wait a bounded grace period, then SIGKILL and reap it."""
    _send_group_signal(process, signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    while True:
        leader_done = process.poll() is not None
        group_done = not _local_group_exists(process)
        if leader_done and group_done:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.05, remaining))
    _send_group_signal(process, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=STOP_GRACE_SECONDS)


class BackendUnavailable(RuntimeError):
    """The configured execution backend cannot be used; this is not a candidate failure."""


def backend_available(config: VerificationConfig) -> bool:

    if config.backend is Backend.LOCAL:
        return True
    if config.backend is Backend.CONTAINER:
        return bool(shutil.which("docker") or shutil.which("podman"))
    return False


def resolve_image_digest(image: str) -> str:
    """Resolve a container tag to an immutable ``image@sha256:`` reference.

    ``docker run`` pulls an absent image implicitly; ``docker image inspect`` does not. Resolution
    therefore has to reach the same result the subsequent run would have: inspect, and if the
    image is absent, pull it and inspect again. Skipping the pull would reject configurations that
    worked before resolution existed.

    Raises :class:`BackendUnavailable` when no engine can answer. Resolution failure is not a
    candidate failure and must not be treated as one: verifying something whose identity is
    unknown is exactly what the evidence schema exists to prevent.
    """
    engine = shutil.which("docker") or shutil.which("podman")
    if not engine:
        raise BackendUnavailable(
            f"cannot resolve image {image!r}: no docker or podman on PATH; pin "
            "verification.image_digest to run without an engine"
        )
    reference = _inspect_digest(engine, image)
    if reference is None:
        pulled = subprocess.run(
            [engine, "pull", image],
            capture_output=True,
            text=True,
            check=False,
            timeout=600,
        )
        if pulled.returncode != 0:
            raise BackendUnavailable(
                f"cannot resolve image {image!r}: pull failed: "
                f"{(pulled.stderr or '').strip()[:200]}; pin verification.image_digest to run "
                "without an engine"
            )
        reference = _inspect_digest(engine, image)
    if reference is None:
        raise BackendUnavailable(
            f"cannot resolve image {image!r} to a digest: no RepoDigests entry after pull; pin "
            "verification.image_digest to run without an engine"
        )
    return reference


def _inspect_digest(engine: str, image: str) -> str | None:
    """The ``repo@sha256:`` reference the engine knows for ``image``, or ``None`` if unknown."""
    completed = subprocess.run(
        [engine, "image", "inspect", "--format", "{{index .RepoDigests 0}}", image],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    reference = (completed.stdout or "").strip()
    if completed.returncode != 0 or "@sha256:" not in reference:
        return None
    return reference


def normalise_image_reference(image: str | None, image_digest: str | None) -> str:
    """The immutable reference to execute and to record.

    Accepts a digest given either as a bare ``sha256:...`` value or as a full
    ``repo@sha256:...`` reference, and pairs a bare digest with the declared image name. A tag
    without a digest is returned unchanged; callers that need identity resolve it first.
    """
    if not image_digest:
        return image or ""
    if "@" in image_digest:
        return image_digest
    # Strip only a tag on the final path segment; a registry port (``host:5000/name``) is part
    # of the repository name and must survive.
    base, slash, last = (image or "").rpartition("/")
    repository = f"{base}{slash}{last.split(':', 1)[0]}"
    return f"{repository}@{image_digest}" if repository else image_digest


@dataclass(frozen=True, slots=True)
class GateResult:
    outcome: Outcome
    steps: tuple[StepResult, ...]
    detail: str = ""
    duration_ms: int = 0


class _BoundedCapture:
    """Keep only the last ``limit`` bytes and record how much was dropped."""

    def __init__(self, limit: int = LOG_CAPTURE_LIMIT_BYTES) -> None:
        self.limit = limit
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.dropped_bytes = 0
        self.dropped_lines = 0

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._lock:
            self._buffer.extend(chunk)
            overflow = len(self._buffer) - self.limit
            if overflow > 0:
                dropped = bytes(self._buffer[:overflow])
                del self._buffer[:overflow]
                self.dropped_bytes += len(dropped)
                self.dropped_lines += dropped.count(b"\n")

    def text(self) -> str:
        with self._lock:
            data = bytes(self._buffer)
            dropped_bytes = self.dropped_bytes
            dropped_lines = self.dropped_lines
        body = data.decode("utf-8", errors="replace").strip()
        if not dropped_bytes:
            return body
        dropped = f"{dropped_bytes} bytes"
        if dropped_lines:
            dropped += f", {dropped_lines} lines"
        marker = f"[... output truncated: {dropped} dropped ...]"
        return f"{marker}\n{body}" if body else marker


def _start_reader(stream: Any, capture: _BoundedCapture) -> threading.Thread:
    def pump() -> None:
        try:
            while chunk := stream.read(65536):
                capture.feed(chunk)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(Exception):
                stream.close()

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    return thread


class _BoundedPipe:
    """An OS pipe drained concurrently so a chatty child cannot block or grow memory."""

    def __init__(self) -> None:
        read_fd, write_fd = os.pipe()
        self._writer = os.fdopen(write_fd, "wb", buffering=0)
        self.capture = _BoundedCapture()
        self._reader = _start_reader(os.fdopen(read_fd, "rb"), self.capture)

    @property
    def writer(self) -> Any:
        return self._writer

    def finish(self, fallback: str | None = None) -> str:
        if fallback:
            self.capture.feed(fallback.encode("utf-8", errors="replace"))
        with contextlib.suppress(OSError):
            self._writer.close()
        self._reader.join(timeout=STOP_GRACE_SECONDS)
        return self.capture.text()


def _combined(stdout: str, stderr: str) -> str:
    return "\n".join(part for part in (stdout, stderr) if part)


def _tail(text: str) -> str:
    text = text.strip()
    if len(text) <= LOG_TAIL_CHARS:
        return text
    dropped = len(text) - LOG_TAIL_CHARS
    return (
        f"[... output truncated: {dropped} characters dropped ...]\n"
        + text[-LOG_TAIL_CHARS:]
    )


def _actionable_stderr(prefix: str, stderr: str) -> bool:
    """Heuristic: provisioning problems are infrastructure, not candidate failures."""
    markers = (
        "Cannot connect to the Docker daemon",
        "docker: not found",
        "permission denied while trying to connect",
        "no such image",
        "pull access denied",
        "Error response from daemon",
        "manifest unknown",
    )
    haystack = stderr.lower()
    return any(marker.lower() in haystack for marker in markers)


#: Exit statuses that cannot be attributed to the candidate. On both backends 126/127 mean the
#: shell could not invoke the command (not executable / not found), and 137/143 are 128 +
#: SIGKILL/SIGTERM, meaning something outside the gate's own verdict removed the process. 125 is
#: reserved for a container-engine error only: a local gate is free to return 125 as its own
#: verdict. 137 is not proof of OOM -- the container is removed by ``--rm``, so the engine note
#: cannot be asked afterwards, and OOM is one of several ways to die that way.
_SIGNAL_EXITS: dict[int, tuple[Outcome, str]] = {
    137: (
        Outcome.UNRESOLVED,
        "the process was killed by SIGKILL; OOM and external kill are indistinguishable here",
    ),
    143: (Outcome.UNRESOLVED, "the process was terminated by SIGTERM (external termination)"),
}
_INVOKE_EXITS: dict[int, tuple[Outcome, str]] = {
    126: (Outcome.INFRASTRUCTURE_FAILURE, "the command could not be invoked"),
    127: (Outcome.INFRASTRUCTURE_FAILURE, "the command was not found (missing runtime)"),
}
_CONTAINER_ONLY_EXITS: dict[int, tuple[Outcome, str]] = {
    125: (Outcome.INFRASTRUCTURE_FAILURE, "the container engine reported an error"),
}


def ambiguous_exit(code: int, backend: str) -> tuple[Outcome, str] | None:
    """The classification for an exit status that is not a candidate verdict, or ``None``.

    Reserved statuses are recognised as infrastructure or unknown rather than a failing test.
    ``None`` means the code is the gate's own verdict and stays a candidate failure.
    """
    for table in (_SIGNAL_EXITS, _INVOKE_EXITS):
        if code in table:
            return table[code]
    if backend == "container" and code in _CONTAINER_ONLY_EXITS:
        return _CONTAINER_ONLY_EXITS[code]
    return None


def _container_name(
    worktree: Path, sequence: int, *, namespace: str = "", category: str = "gate"
) -> str:
    rest = re.sub(r"[^a-zA-Z0-9_.-]", "-", f"{worktree.name}-{category}-{sequence}")
    prefix = f"rco-{namespace}-" if namespace else "rco-"
    return (prefix + rest)[:63]


def _container_is_absent(completed: subprocess.CompletedProcess[str]) -> bool:
    text = f"{completed.stdout or ''}\n{completed.stderr or ''}".lower()
    return any(marker in text for marker in ("no such container", "no such object", "not found"))


def _container_is_not_running(completed: subprocess.CompletedProcess[str]) -> bool:
    text = f"{completed.stdout or ''}\n{completed.stderr or ''}".lower()
    return "is not running" in text


def _with_cleanup_warnings(text: str, warnings: tuple[str, ...]) -> str:
    if not warnings:
        return text
    return text + "\ncleanup warning: " + "; ".join(warnings)


def _container_user() -> str:
    """Non-root container uid:gid. Root on the host must not become root in the container."""
    uid = os.getuid()
    gid = os.getgid()
    if uid == 0:
        uid = gid = 65534
    return f"{uid}:{gid}"


class Verifier:
    """Runs the configured gates over one integrated worktree."""

    def __init__(self, config: RunConfig, workdir_root: Path | None = None) -> None:
        self.config = config
        self.verification = config.verification
        self.workdir_root = workdir_root or Path(".rco")
        refusal = untrusted_local_refusal(config)
        if refusal is not None:
            raise ValueError(refusal)
        if self.verification.backend.value == "container" and not backend_available(
            self.verification
        ):
            raise BackendUnavailable(
                "verification.backend=container requires docker or podman on PATH"
            )
        if self.verification.backend.value == "container" and not self.verification.image:
            raise BackendUnavailable("container backend requires verification.image")
        self._resolved_image: str | None = None
        #: A fresh identity per verifier/run, combined with the worktree (candidate/attempt) and
        #: gate below so a container name is unique and ownership is unambiguous.
        self._container_namespace = uuid.uuid4().hex[:8]
        self._container_serial = 0
        self._container_lock = threading.Lock()
        self._owned_containers: set[str] = set()

    def _next_container_name(self, worktree: Path, category: str, index: int) -> str:
        with self._container_lock:
            self._container_serial += 1
            namespace = f"{self._container_namespace}-{self._container_serial}"
            name = _container_name(worktree, index, namespace=namespace, category=category)
            self._owned_containers.add(name)
        return name

    def _engine_cleanup_command(
        self, argv: list[str]
    ) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                env=_engine_env(),
                timeout=CLEANUP_TIMEOUT_SECONDS,
                check=False,
            )
            return completed, None
        except subprocess.TimeoutExpired:
            return None, f"timed out after {CLEANUP_TIMEOUT_SECONDS}s"
        except Exception as exc:
            return None, str(exc)

    def _cleanup_container(self, engine: str, name: str) -> tuple[str, ...]:
        """Stop, kill if needed, and remove only ``name`` with bounded timeouts.

        Returns observable warnings instead of raising, so cleanup can never replace the
        original step outcome or exception. Absence/already-stopped is not a failure.
        """
        warnings: list[str] = []

        def failure(action: str, completed: subprocess.CompletedProcess[str]) -> str:
            detail = _tail(completed.stderr or completed.stdout or "")
            suffix = f": {detail}" if detail else ""
            return (
                f"cleanup {action} for owned container {name} "
                f"exited {completed.returncode}{suffix}"
            )

        stop_completed, stop_error = self._engine_cleanup_command(
            [engine, "stop", "--time", str(STOP_GRACE_SECONDS), name]
        )
        absent = False
        stop_ok = False
        if stop_error is not None:
            warnings.append(f"cleanup stop for owned container {name} failed: {stop_error}")
        elif stop_completed is not None:
            if stop_completed.returncode == 0:
                stop_ok = True
            elif _container_is_absent(stop_completed):
                absent = True
            elif _container_is_not_running(stop_completed):
                stop_ok = True
            else:
                warnings.append(failure("stop", stop_completed))

        if not absent:
            if not stop_ok:
                kill_completed, kill_error = self._engine_cleanup_command([engine, "kill", name])
                if kill_error is not None:
                    warnings.append(
                        f"cleanup kill for owned container {name} failed: {kill_error}"
                    )
                elif (
                    kill_completed is not None
                    and kill_completed.returncode != 0
                    and not _container_is_absent(kill_completed)
                    and not _container_is_not_running(kill_completed)
                ):
                    warnings.append(failure("kill", kill_completed))

            rm_completed, rm_error = self._engine_cleanup_command(
                [engine, "rm", "--force", name]
            )
            if rm_error is not None:
                warnings.append(f"cleanup rm for owned container {name} failed: {rm_error}")
            elif (
                rm_completed is not None
                and rm_completed.returncode != 0
                and not _container_is_absent(rm_completed)
            ):
                warnings.append(failure("rm", rm_completed))

        return tuple(self._redact(warning) for warning in warnings)

    @property
    def resolved_image(self) -> str:
        """The immutable reference this verifier executes under.

        Resolved once per verifier: a mutable tag resolved per step could put two steps of one
        candidate in two different images, and an identity recorded against a tag could later
        replay a verdict produced by a different image.
        """
        if self._resolved_image is None:
            if self.verification.image_digest:
                self._resolved_image = normalise_image_reference(
                    self.verification.image, self.verification.image_digest
                )
            elif self.verification.image:
                resolved = resolve_image_digest(self.verification.image)
                self._resolved_image = normalise_image_reference(self.verification.image, resolved)
            else:  # pragma: no cover - the constructor rejects this for the container backend
                self._resolved_image = ""
        return self._resolved_image

    # -- public API -------------------------------------------------------------------

    @timed("gates")
    def verify(self, worktree: Path) -> GateResult:
        """Run setup, then build, then test. Stop at the first failing gate.

        PASS requires at least one acceptance gate (``build`` or ``test``). A configuration
        whose only commands are ``setup`` provisions the environment and is reported as
        ``UNRESOLVED``, never as a pass.
        """
        if not self.verification.has_gates:
            if self.verification.has_any_commands:
                detail = (
                    "only setup commands are configured; setup provisions the environment and is "
                    "not an acceptance gate. Declare verification.build or verification.test, or "
                    "move a command that does assert the candidate into build/test."
                )
            else:
                detail = (
                    "no verification gates configured; refusing to report PASS. "
                    "Declare verification.build or verification.test in the configuration."
                )
            return GateResult(
                outcome=Outcome.UNRESOLVED,
                steps=(),
                detail=detail,
            )

        started = time.monotonic()
        steps: list[StepResult] = []
        for category, commands in (
            ("setup", self.verification.setup),
            ("build", self.verification.build),
            ("test", self.verification.test),
        ):
            for index, command in enumerate(commands, start=1):
                try:
                    step = self._run_step(worktree, category, index, command)
                except (TimeoutError, subprocess.TimeoutExpired) as exc:
                    return GateResult(
                        outcome=Outcome.INFRASTRUCTURE_FAILURE,
                        steps=tuple(steps),
                        detail=f"{category} step {index} was interrupted: {exc}",
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                steps.append(step)
                if step.timed_out:
                    # Recorded by the verifier when its own timeout fired. A command that
                    # *returned* 124 is an ordinary failing test, not this state. This is
                    # checked before the exit-code test because a timed-out step has no exit
                    # code of its own.
                    return GateResult(
                        outcome=Outcome.TIMEOUT,
                        steps=tuple(steps),
                        detail=_with_cleanup_warnings(
                            f"{category} step {index} exceeded "
                            f"{self.verification.timeout_seconds}s",
                            step.warnings,
                        ),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                if step.start_failed or step.exit_code is None:
                    return GateResult(
                        outcome=Outcome.INFRASTRUCTURE_FAILURE,
                        steps=tuple(steps),
                        detail=_with_cleanup_warnings(
                            f"{category} step {index} could not start", step.warnings
                        ),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                if step.signalled:
                    # A signal removed the process; that is the environment, not the candidate.
                    return GateResult(
                        outcome=Outcome.INFRASTRUCTURE_FAILURE,
                        steps=tuple(steps),
                        detail=(
                            f"{category} step {index} was terminated by signal "
                            f"{-step.exit_code}"
                        ),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                if step.exit_code != 0 and (
                    ambiguous := ambiguous_exit(
                        step.exit_code, self.verification.backend.value
                    )
                ):
                    # A shell or container-engine reserved status, or 128 + signal, does not
                    # say the candidate failed its gates. Fail closed: an unknown is never a
                    # licence to prove infeasibility. The reason is recorded so a reader can
                    # tell which ambiguity was hit (exit 137 is documented as unresolved
                    # because OOM cannot be confirmed once the container has been removed).
                    ambiguous_outcome, reason = ambiguous
                    return GateResult(
                        outcome=ambiguous_outcome,
                        steps=tuple(steps),
                        detail=(
                            f"{category} step {index} exited {step.exit_code}: {reason} "
                            f"({command})"
                        ),
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
                if step.exit_code != 0:
                    outcome = (
                        Outcome.BUILD_FAILURE if category == "build" else Outcome.TEST_FAILURE
                    )
                    if category == "setup":
                        outcome = Outcome.INFRASTRUCTURE_FAILURE
                    return GateResult(
                        outcome=outcome,
                        steps=tuple(steps),
                        detail=f"{category} step {index} exited {step.exit_code}: {command}",
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
        return GateResult(
            outcome=Outcome.PASS,
            steps=tuple(steps),
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    # -- execution --------------------------------------------------------------------

    def _run_step(
        self, worktree: Path, category: str, index: int, command: str
    ) -> StepResult:
        if self.verification.backend.value == "container":
            return self._run_container_step(worktree, category, index, command)
        return self._run_local_step(worktree, category, index, command)

    def _base_env(self) -> dict[str, str]:
        """The allowlisted environment candidate code runs under.

        Only a small set of runtime variables is inherited; provider tokens, SSH agents, cloud
        credentials and container daemon sockets are dropped. Declared ``verification.env`` is
        added on top.
        """
        env = _allowed_runtime_env()
        env.update(self.verification.env)
        env.setdefault("CI", "1")
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        return env

    def _redact(self, text: str) -> str:
        """Remove configured secret values from a log tail or diagnostic."""
        secret_values = [
            value
            for name, value in self.verification.env.items()
            if value and (is_secret_env(name) or _SECRET_VALUE.search(value))
        ]
        for value in sorted(secret_values, key=len, reverse=True):
            text = text.replace(value, "***")
        return text

    def _run_local_step(
        self, worktree: Path, category: str, index: int, command: str
    ) -> StepResult:
        """Run one local gate command with bounded process-group termination.

        On POSIX the shell starts in a new session/process group, so descendants share its
        group. On timeout, cancellation (``KeyboardInterrupt``/``CancelledError``) or any other
        exception the whole group receives SIGTERM, the group is given a bounded grace period,
        then it receives SIGKILL and the direct child is reaped. Windows has no POSIX process
        groups: termination there is best-effort and only targets the direct child, so
        descendants may survive. A real timeout is recorded via ``timed_out`` and never as
        exit code 124; a command that genuinely returns 124 is an ordinary command result.
        """
        started = time.monotonic()
        argv = (
            [
                sys.executable,
                "-c",
                _LOCAL_STEP_WRAPPER,
                str(STOP_GRACE_SECONDS / 2),
                "/bin/sh",
                "-c",
                command,
            ]
            if os.name == "posix"
            else ["/bin/sh", "-c", command]
        )
        try:
            process = subprocess.Popen(
                argv,
                cwd=str(worktree),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._base_env(),
                start_new_session=os.name == "posix",
            )
        except OSError as exc:
            return StepResult(
                name=f"{category}-{index}",
                category=category,
                command=command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                log_tail=str(exc),
                start_failed=True,
            )
        stdout_capture = _BoundedCapture()
        stderr_capture = _BoundedCapture()
        readers = [
            _start_reader(process.stdout, stdout_capture),
            _start_reader(process.stderr, stderr_capture),
        ]

        def finish_log() -> str:
            for reader in readers:
                reader.join(timeout=STOP_GRACE_SECONDS)
            return self._redact(
                _combined(stdout_capture.text(), stderr_capture.text())
            )

        try:
            process.wait(timeout=self.verification.timeout_seconds)
        except subprocess.TimeoutExpired:
            _terminate_local_process(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=STOP_GRACE_SECONDS)
            return StepResult(
                name=f"{category}-{index}",
                category=category,
                command=command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                log_tail=finish_log(),
                timed_out=True,
            )
        except BaseException:
            _terminate_local_process(process)
            with contextlib.suppress(BaseException):
                process.wait(timeout=STOP_GRACE_SECONDS)
            finish_log()
            raise
        return StepResult(
            name=f"{category}-{index}",
            category=category,
            command=command,
            exit_code=process.returncode,
            duration_ms=int((time.monotonic() - started) * 1000),
            log_tail=finish_log(),
        )

    def _container_argv(
        self,
        worktree: Path,
        index: int,
        command: str,
        *,
        category: str = "gate",
        container_name: str | None = None,
    ) -> list[str]:
        engine = shutil.which("docker") or shutil.which("podman") or "docker"
        resources = self.config.resources
        # Building the argv is pure formatting and must not require an engine; execution
        # resolves the immutable image reference first (_run_container_step), so what actually
        # runs is always the resolved digest.
        image = self._resolved_image or normalise_image_reference(
            self.verification.image, self.verification.image_digest
        )
        argv = [
            engine,
            "run",
            "--rm",
            "--name",
            container_name
            or _container_name(
                worktree, index, namespace=self._container_namespace, category=category
            ),
            "--workdir",
            "/workspace",
            "--volume",
            f"{worktree.resolve()}:/workspace",
            "--cpus",
            str(resources.cpu_per_worker),
            "--memory",
            f"{resources.memory_mb_per_worker}m",
            "--user",
            _container_user(),
            "--pids-limit",
            "512",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=256m",
            "--read-only",
        ]
        if not resources.network:
            argv += ["--network", "none"]
        for key, value in self.verification.env.items():
            argv += ["--env", f"{key}={value}"]
        argv += ["--env", "CI=1", "--env", "PYTHONDONTWRITEBYTECODE=1"]
        # Git refuses worktrees owned by another uid; mark them safe inside the container.
        argv += [image, "sh", "-c", command]
        return argv

    def _run_container_step(
        self, worktree: Path, category: str, index: int, command: str
    ) -> StepResult:
        started = time.monotonic()
        _ = self.resolved_image
        engine = shutil.which("docker") or shutil.which("podman") or "docker"
        container_name = self._next_container_name(worktree, category, index)
        argv = self._container_argv(
            worktree,
            index,
            command,
            category=category,
            container_name=container_name,
        )
        out_pipe = _BoundedPipe()
        err_pipe = _BoundedPipe()
        try:
            completed = subprocess.run(
                argv,
                cwd=str(worktree),
                stdout=out_pipe.writer,
                stderr=err_pipe.writer,
                text=True,
                env=_engine_env(),
                timeout=self.verification.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            warnings = self._cleanup_container(engine, container_name)
            out_pipe.finish()
            err_pipe.finish()
            return StepResult(
                name=f"{category}-{index}",
                category=category,
                command=command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                log_tail=_with_cleanup_warnings("container execution timed out", warnings),
                timed_out=True,
                warnings=warnings,
            )
        except OSError as exc:
            out_pipe.finish()
            err_pipe.finish()
            warnings = self._cleanup_container(engine, container_name)
            return StepResult(
                name=f"{category}-{index}",
                category=category,
                command=command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                log_tail=_with_cleanup_warnings(str(exc), warnings),
                start_failed=True,
                warnings=warnings,
            )
        except BaseException:
            # Cancellation and any other exception: remove only the container this run owns,
            # then let the original exception propagate unchanged.
            out_pipe.finish()
            err_pipe.finish()
            self._cleanup_container(engine, container_name)
            raise
        stdout = out_pipe.finish(completed.stdout)
        stderr = err_pipe.finish(completed.stderr)
        if completed.returncode != 0 and _actionable_stderr("container", stderr):
            return StepResult(
                name=f"{category}-{index}",
                category=category,
                command=command,
                exit_code=None,
                duration_ms=int((time.monotonic() - started) * 1000),
                log_tail=stderr,
                start_failed=True,
            )
        return StepResult(
            name=f"{category}-{index}",
            category=category,
            command=command,
            exit_code=completed.returncode,
            duration_ms=int((time.monotonic() - started) * 1000),
            log_tail=self._redact(_combined(stdout, stderr)),
        )
