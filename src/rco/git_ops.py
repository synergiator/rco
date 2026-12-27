"""Git plumbing: reading a repository, pinning a snapshot, integrating ordered candidates.

Only the Git CLI is used, so merge semantics are exactly the ones a maintainer would get.
Every candidate is integrated in its own worktree created from the pinned base commit; the
source repository is never modified and no upstream ref is ever written.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from rco.models import Exclusion, PrefixState, PullRequest, Snapshot, digest
from rco.profiling import timed

FIXED_IDENT = {
    "GIT_AUTHOR_NAME": "RCO",
    "GIT_AUTHOR_EMAIL": "rco@localhost.invalid",
    "GIT_COMMITTER_NAME": "RCO",
    "GIT_COMMITTER_EMAIL": "rco@localhost.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}


#: Bounded timeout and termination grace for every Git plumbing subprocess.
GIT_TIMEOUT_SECONDS = 120
GIT_STOP_GRACE_SECONDS = 1


class GitError(RuntimeError):
    """A Git command failed in a way that is not a candidate conflict."""


class GitInterrupted(GitError):
    """A Git subprocess timed out, was signalled or was cancelled."""


def _git_group_signal(process: subprocess.Popen[str], signal_number: int) -> None:
    """Signal the Git process group, or the direct child where groups are unavailable."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal_number)
        elif signal_number == signal.SIGKILL:
            process.kill()
        else:
            process.terminate()
    except OSError:
        pass


def _git_group_exists(process: subprocess.Popen[str]) -> bool:
    if os.name != "posix":
        return process.poll() is None
    try:
        os.killpg(process.pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_git_process(process: subprocess.Popen[str]) -> None:
    """SIGTERM the Git process group, wait a bounded grace period, then SIGKILL and reap."""
    _git_group_signal(process, signal.SIGTERM)
    deadline = time.monotonic() + GIT_STOP_GRACE_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None and not _git_group_exists(process):
            break
        time.sleep(0.05)
    _git_group_signal(process, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=GIT_STOP_GRACE_SECONDS)


#: Git configuration overrides applied to every plumbing invocation. Hooks and fsmonitor are
#: disabled on the command line so candidate-controlled or host repository configuration cannot
#: execute a command during checkout, merge or worktree creation. Credential helpers are cleared
#: because provider authentication happens in the provider, never through repository plumbing.
SAFE_GIT_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "credential.helper=",
    "-c",
    "core.pager=cat",
)

#: Ambient Git variables stripped before plumbing runs: they let the caller redirect Git at
#: another repository/index/object store, which is a host-configuration hazard.
_GIT_ENV_SCRUB = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
)


def _git_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_SCRUB}
    for key in list(env):
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(key, None)
    env.update(FIXED_IDENT)
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
    )
    return env


@timed("git")
def run_git(
    args: list[str],
    cwd: str | Path,
    *,
    check: bool = True,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
    timeout: float | None = GIT_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    full_env = _git_env()
    if env:
        full_env.update(env)
    argv = ["git", *SAFE_GIT_CONFIG, *args]
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=subprocess.PIPE if input_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=full_env,
            start_new_session=os.name == "posix",
        )
    except OSError as exc:
        raise GitError(f"git {' '.join(args)} could not start: {exc}") from exc
    try:
        stdout, stderr = process.communicate(input=input_text, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        _terminate_git_process(process)
        raise GitInterrupted(
            f"git {' '.join(args)} timed out after {timeout}s"
        ) from exc
    except BaseException:
        _terminate_git_process(process)
        raise
    completed = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
    if check and completed.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed ({completed.returncode}): "
            f"{(completed.stderr or completed.stdout).strip()}"
        )
    return completed


def git_version(path: str | Path | None = None) -> str:
    return run_git(["--version"], Path.cwd() if path is None else path).stdout.strip()


_query_git_version = git_version


def repo_identity(path: str | Path) -> str:
    """Stable identity: remote URL when present, otherwise the absolute path."""
    path = Path(path)
    remote = run_git(["config", "--get", "remote.origin.url"], path, check=False)
    if remote.returncode == 0 and remote.stdout.strip():
        return remote.stdout.strip()
    return str(path.resolve())


def resolve_commit(path: str | Path, ref: str) -> str:
    completed = run_git(["rev-parse", "--verify", f"{ref}^{{commit}}"], path, check=False)
    if completed.returncode != 0:
        raise GitError(f"cannot resolve {ref!r} to a commit in {path}")
    return completed.stdout.strip()


def list_refs(path: str | Path, pattern: str) -> list[tuple[str, str]]:
    """List refs matching a pattern as (short name, sha), sorted by short name."""
    completed = run_git(
        ["for-each-ref", "--format=%(refname:short)%09%(objectname)", pattern], path, check=False
    )
    if completed.returncode != 0:
        return []
    entries: list[tuple[str, str]] = []
    for line in completed.stdout.splitlines():
        if not line.strip():
            continue
        name, _, sha = line.partition("\t")
        entries.append((name.strip(), sha.strip()))
    return sorted(entries)


def changed_files(path: str | Path, base_sha: str, head_sha: str) -> tuple[str, ...]:
    completed = run_git(
        ["diff", "--name-only", f"{base_sha}...{head_sha}"], path, check=False
    )
    if completed.returncode != 0:
        return ()
    return tuple(line for line in completed.stdout.splitlines() if line)


def changed_lines(path: str | Path, base_sha: str, head_sha: str) -> int:
    completed = run_git(
        ["diff", "--numstat", f"{base_sha}...{head_sha}"], path, check=False
    )
    if completed.returncode != 0:
        return 0
    total = 0
    for line in completed.stdout.splitlines():
        added, _, removed = line.partition("\t")
        for token in (added, removed.split("\t")[0] if "\t" in removed else removed):
            if token.isdigit():
                total += int(token)
    return total


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def diff_hunks(
    path: str | Path, base_sha: str, head_sha: str
) -> dict[str, tuple[tuple[int, int], ...]]:
    """Changed-line intervals per normalised destination path for ``base...head``.

    Reads ``git diff --unified=0 --no-ext-diff --no-renames`` so hunk ranges are exact and not
    widened by context. Git reports a rename at its destination with ``--no-renames`` as a
    delete/add; the graph treats those as ordinary paths. Binary files carry no hunk lines and
    therefore no intervals (the interaction module records that as unknown rather than empty).
    """
    completed = run_git(
        [
            "diff",
            "--unified=0",
            "--no-color",
            "--no-ext-diff",
            "--no-renames",
            f"{base_sha}...{head_sha}",
        ],
        path,
        check=False,
    )
    if completed.returncode != 0:
        return {}
    spans: dict[str, list[tuple[int, int]]] = {}
    current: str | None = None
    header_old = False
    in_hunk = False
    for line in completed.stdout.splitlines():
        if line.startswith("diff --git "):
            # A new file block: headers may follow; content lines inside a previous hunk could
            # themselves start with ``--- `` or ``+++ `` and must not be read as headers.
            header_old = False
            in_hunk = False
            current = None
            continue
        if not in_hunk and line.startswith("--- "):
            header_old = True
            continue
        if not in_hunk and header_old and line.startswith("+++ "):
            target = line[4:].strip()
            current = None if target == "/dev/null" else target.removeprefix("b/")
            header_old = False
            continue
        if line.startswith("@@"):
            in_hunk = current is not None
            if current is None:
                continue
        if not in_hunk or current is None:
            continue
        match = _HUNK.match(line)
        if not match:
            continue
        start = int(match.group(3))
        count = int(match.group(4)) if match.group(4) is not None else 1
        # A pure deletion has an empty new range anchored at ``start``; overlap is still
        # meaningful at the deletion point.
        end = start if count <= 0 else start + count - 1
        spans.setdefault(current, []).append((start, end))
    return {key: tuple(value) for key, value in sorted(spans.items())}


def binary_changed_files(path: str | Path, base_sha: str, head_sha: str) -> tuple[str, ...]:
    """Paths whose ``base...head`` diff is binary (``git diff --numstat`` reports ``-`` counts)."""
    completed = run_git(
        ["diff", "--numstat", "--no-renames", f"{base_sha}...{head_sha}"], path, check=False
    )
    if completed.returncode != 0:
        return ()
    binary: list[str] = []
    for line in completed.stdout.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3 and parts[0] == "-" and parts[1] == "-":
            binary.append(parts[2].strip())
    return tuple(sorted(binary))


def patch_id(path: str | Path, base_sha: str, head_sha: str) -> str:
    """Stable patch identity for ``base...head``, or ``""`` when the diff is empty/unavailable.

    ``git patch-id --stable`` hashes the diff content ignoring line numbers and whitespace in
    the commit header, so two PRs repeating the same change get the same id. Equal ids are a
    *duplicate patch* hint, never semantic equivalence or an automatic exclusion.
    """
    diff = run_git(
        ["diff", "--no-color", "--no-ext-diff", "--no-renames", f"{base_sha}...{head_sha}"],
        path,
        check=False,
    )
    if diff.returncode != 0 or not diff.stdout.strip():
        return ""
    hashed = run_git(["patch-id", "--stable"], path, input_text=diff.stdout, check=False)
    if hashed.returncode != 0:
        return ""
    first = (hashed.stdout or "").strip().splitlines()
    return first[0].split()[0] if first else ""


def ancestor_heads(path: str | Path, base_sha: str, head_sha: str) -> frozenset[str]:
    """Commit shas on the ``base..head`` history, including ``head`` itself.

    Used to detect stacked PRs: a PR whose head commit appears in another PR's ancestry.
    """
    completed = run_git(["rev-list", f"{base_sha}..{head_sha}"], path, check=False)
    if completed.returncode != 0:
        return frozenset()
    return frozenset(line.strip() for line in completed.stdout.splitlines() if line.strip())


_PR_ID = re.compile(r"(\d+)")


def _pr_id(name: str) -> str:
    match = _PR_ID.search(name.rsplit("/", 1)[-1])
    return match.group(1) if match else name.rsplit("/", 1)[-1]


def commit_subject(path: str | Path, sha: str) -> str:
    completed = run_git(["log", "-1", "--format=%s", sha], path, check=False)
    return completed.stdout.strip() if completed.returncode == 0 else ""


def snapshot_local(
    path: str | Path,
    base_ref: str = "main",
    *,
    include_drafts: bool = False,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
    ref_pattern: str = "refs/heads/pr/*",
) -> Snapshot:
    """Pin a local repository: base commit plus every ref matching ``ref_pattern``.

    Local repositories have no draft metadata; ``include_drafts`` is accepted for parity with
    provider-based snapshots. Refs that cannot be resolved are recorded as exclusions rather
    than silently dropped.
    """
    path = Path(path)
    base_sha = resolve_commit(path, base_ref)
    refs = list_refs(path, ref_pattern)
    include = [item for item in (include or []) if item]
    exclude = [item for item in (exclude or []) if item]

    prs: list[PullRequest] = []
    excluded: list[Exclusion] = []
    seen: dict[str, str] = {}

    for name, sha in refs:
        pr_id = _pr_id(name)
        if include and pr_id not in include:
            excluded.append(Exclusion(id=pr_id, ref=name, reason="not in include list"))
            continue
        if pr_id in exclude:
            excluded.append(Exclusion(id=pr_id, ref=name, reason="explicitly excluded"))
            continue
        if pr_id in seen:
            excluded.append(
                Exclusion(id=pr_id, ref=name, reason=f"duplicate PR id (also {seen[pr_id]})")
            )
            continue
        if not include_drafts and name.rsplit("/", 1)[-1].startswith("draft/"):
            excluded.append(Exclusion(id=pr_id, ref=name, reason="draft"))
            continue
        resolved = run_git(["rev-parse", "--verify", f"{sha}^{{commit}}"], path, check=False)
        if resolved.returncode != 0:
            excluded.append(Exclusion(id=pr_id, ref=name, reason="unresolvable ref"))
            continue
        head_sha = resolved.stdout.strip()
        seen[pr_id] = name
        prs.append(
            PullRequest(
                id=pr_id,
                ref=name,
                sha=head_sha,
                title=commit_subject(path, head_sha),
                changed_files=changed_files(path, base_sha, head_sha),
                changed_lines=changed_lines(path, base_sha, head_sha),
            )
        )

    prs.sort(key=lambda pr: (pr.id.zfill(12)))
    return Snapshot(
        repo_path=str(path.resolve()),
        repo_identity=repo_identity(path),
        base_ref=base_ref,
        base_sha=base_sha,
        prs=tuple(prs),
        total_open_prs=len(refs),
        git_version=git_version(),
        excluded=tuple(excluded),
    )


# --------------------------------------------------------------------------------------
# Integration
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class IntegrationState:
    """One intermediate state of an ordered integration."""

    step: int
    pr_id: str | None
    head_sha: str | None
    ok: bool
    commit: str | None = None
    tree: str | None = None
    conflict_files: tuple[str, ...] = ()
    message: str = ""
    #: Raw exit status of the ``git merge`` for a failed step, kept machine-readably so a reader
    #: does not have to parse the message to tell an engine failure from a conflict.
    returncode: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "pr_id": self.pr_id,
            "head_sha": self.head_sha,
            "ok": self.ok,
            "commit": self.commit,
            "tree": self.tree,
            "conflict_files": list(self.conflict_files),
            "message": self.message,
            "returncode": self.returncode,
        }


class IntegrationStatus(StrEnum):
    """How an ordered integration ended.

    ``ERROR`` is deliberately distinct from ``CONFLICT``: a merge command that exited non-zero
    without an unmerged index (a missing object, a permission error, a full disk, a rejected hook)
    says nothing about the candidate's trees, and only ``CONFLICT`` may inform a proof.
    """

    OK = "OK"
    CONFLICT = "CONFLICT"
    ERROR = "ERROR"
    INTERRUPTED = "INTERRUPTED"


@dataclass(frozen=True, slots=True)
class IntegrationResult:
    states: tuple[IntegrationState, ...]
    worktree: Path
    head_sha: str
    tree_sha: str | None
    conflict_files: tuple[str, ...] = ()
    detail: str = ""
    #: Typed outcome of the integration. ``ok`` is a convenience view for callers that only
    #: distinguish success from failure; the three-way status is what classification reads.
    status: IntegrationStatus = IntegrationStatus.OK
    #: Return code of the failing git merge, when one failed.
    returncode: int | None = None
    #: Leading ordered steps supplied by a recorded prefix state instead of being merged again.
    reused_steps: int = 0
    #: Number of ``git merge`` invocations performed in this integration (the per-run merge cost).
    merge_count: int = 0

    @property
    def ok(self) -> bool:
        return self.status is IntegrationStatus.OK


#: Serialises worktree administration: `git worktree add/remove` mutate shared state in the
#: repository's `worktrees/` directory, so concurrent candidates must not race there.
_WORKTREE_LOCK = threading.Lock()

_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _path_token(value: object, *, limit: int = 48) -> str:
    """Return a bounded, filesystem-safe path component for an identifier."""
    text = str(value)
    safe = _UNSAFE_PATH_CHARS.sub("_", text).strip("._-") or "x"
    return safe[:limit]


def allocate_worktree_path(
    work_root: str | Path,
    run_id: str,
    worker_id: int | str,
    attempt: int,
    kind: str = "cand",
    *,
    namespace: str = "",
    discriminator: str | int | None = None,
) -> Path:
    """Return a filesystem-safe worktree path keyed by run, worker and attempt.

    The readable prefix keeps the owning run/worker/attempt visible, while the digest of the
    full raw key keeps distinct tuples distinct even after filesystem sanitisation truncates or
    replaces characters. ``discriminator`` separates worktrees that share the same
    run/worker/attempt tuple (for example incremental prefixes or distinct candidates handled by
    one worker).
    """
    run_part = _path_token(run_id)
    worker_part = _path_token(worker_id, limit=24)
    attempt_part = _path_token(attempt, limit=12)
    kind_part = _path_token(kind, limit=24) or "cand"
    namespace_part = (
        _UNSAFE_PATH_CHARS.sub("_", str(namespace)).lstrip("._-")[:24] if namespace else ""
    )
    raw_key = "\x00".join(
        (
            str(run_id),
            str(worker_id),
            str(attempt),
            str(kind),
            str(namespace),
            "" if discriminator is None else str(discriminator),
        )
    )
    fingerprint = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
    name = f"{namespace_part}{kind_part}-r{run_part}-w{worker_part}-a{attempt_part}"
    if discriminator is not None:
        name += f"-{_path_token(discriminator, limit=32)}"
    name += f"-{fingerprint}"
    return Path(work_root) / name


class AllocationScope:
    """Worktree paths handed out while one batch evaluation is in flight."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._paths: set[Path] = set()

    def record(self, path: Path) -> None:
        with self._lock:
            self._paths.add(path)

    def pending(self) -> tuple[Path, ...]:
        with self._lock:
            return tuple(sorted(self._paths))

    def clear(self) -> None:
        with self._lock:
            self._paths.clear()


class WorktreeAllocator:
    """Hands out unique detached-worktree paths for one evaluation pipeline.

    Paths are keyed by run id, worker id and attempt number. ``worker_id`` defaults to a stable
    per-thread id so concurrent ``BatchEvaluator`` workers never share a checkout; explicit
    ``worker_id``/``attempt`` values override it. The allocator is thread-safe.
    """

    def __init__(
        self,
        work_root: Path,
        *,
        namespace: str = "",
        run_id: str = "run",
        worker_id: int | str | None = None,
    ) -> None:
        self.work_root = Path(work_root)
        self.namespace = namespace
        self.run_id = str(run_id)
        self.worker_id = worker_id
        self._lock = threading.Lock()
        self._seq = 0
        self._thread_workers: dict[int, str] = {}
        self._next_thread_worker = 0
        self._scopes: list[AllocationScope] = []

    @contextlib.contextmanager
    def scope(self) -> Iterator[AllocationScope]:
        """Track every path allocated inside this scope so a failed batch can remove them."""
        scope = AllocationScope()
        with self._lock:
            self._scopes.append(scope)
        try:
            yield scope
        finally:
            with self._lock:
                self._scopes.remove(scope)

    def cleanup(self, scope: AllocationScope, repo: Path) -> None:
        """Remove every path recorded in ``scope``, idempotently and in any creation state."""
        for path in scope.pending():
            remove_worktree(repo, path)
        scope.clear()

    def current_worker_id(self) -> str:
        """Stable worker id for the calling thread, assigned lazily under a lock."""
        ident = threading.get_ident()
        with self._lock:
            existing = self._thread_workers.get(ident)
            if existing is None:
                self._next_thread_worker += 1
                existing = f"t{self._next_thread_worker}"
                self._thread_workers[ident] = existing
            return existing

    def allocate(
        self,
        kind: str,
        *,
        worker_id: int | str | None = None,
        attempt: int | None = None,
        discriminator: str | int | None = None,
    ) -> Path:
        with self._lock:
            self._seq += 1
            sequence = self._seq
        resolved_worker = (
            worker_id
            if worker_id is not None
            else self.worker_id
            if self.worker_id is not None
            else self.current_worker_id()
        )
        resolved_attempt = sequence if attempt is None else attempt
        path = allocate_worktree_path(
            self.work_root,
            self.run_id,
            resolved_worker,
            resolved_attempt,
            kind,
            namespace=self.namespace,
            discriminator=discriminator,
        )
        with self._lock:
            for scope in self._scopes:
                scope.record(path)
        return path


def create_worktree(repo: Path, base_sha: str, destination: Path) -> Path:
    """Create a detached worktree at ``base_sha``."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _WORKTREE_LOCK:
        run_git(["worktree", "add", "--detach", str(destination), base_sha], repo)
    return destination


def remove_worktree(repo: Path, destination: Path) -> None:
    """Remove a worktree idempotently, whether it was fully created, half-created or absent."""
    with _WORKTREE_LOCK:
        with contextlib.suppress(GitError, OSError):
            run_git(["worktree", "remove", "--force", str(destination)], repo, check=False)
        if destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        with contextlib.suppress(GitError, OSError):
            run_git(["worktree", "prune"], repo, check=False)


def head_of(worktree: Path) -> str:
    return run_git(["rev-parse", "HEAD"], worktree).stdout.strip()


def _worktree_is_clean(worktree: Path) -> bool:
    completed = run_git(["status", "--porcelain"], worktree, check=False)
    return completed.returncode == 0 and not completed.stdout.strip()


def _reset_worktree_for_cold_integration(repo: Path, worktree: Path, base_sha: str) -> None:
    if _worktree_is_clean(worktree):
        try:
            if head_of(worktree) == base_sha:
                return
        except GitError:
            pass
    run_git(["reset", "--hard", base_sha], worktree, check=False)
    run_git(["clean", "-fd"], worktree, check=False)


def _prefix_state_compatible(
    state: PrefixState,
    *,
    key: str,
    snapshot_digest: str,
    base_sha: str,
    order: tuple[tuple[str, str], ...],
    length: int,
) -> bool:
    if state.key != key or not state.commit or not state.tree:
        return False
    if state.snapshot_digest and state.snapshot_digest != snapshot_digest:
        return False
    if state.base_sha and state.base_sha != base_sha:
        return False
    ids = tuple(pr_id for pr_id, _ in order[:length])
    heads = tuple(head_sha for _, head_sha in order[:length])
    if state.ordered_heads and tuple(state.ordered_heads) != heads:
        return False
    if state.ordered_ids and tuple(state.ordered_ids) != ids:
        return False
    return not (state.step and state.step != length)


def _load_valid_prefix(
    prefix_store: Any, key: str, repo: Path, expected_tree: str | None
) -> PrefixState | None:
    try:
        state = prefix_store.load_prefix(key, repo)
    except Exception:
        return None
    if state is None or not state.commit or not state.tree:
        return None
    if expected_tree is not None and state.tree != expected_tree:
        return None
    tree = run_git(["rev-parse", f"{state.commit}^{{tree}}"], repo, check=False)
    if tree.returncode != 0 or tree.stdout.strip() != state.tree:
        return None
    return state


def find_reusable_prefix(
    order: tuple[tuple[str, str], ...],
    *,
    snapshot_digest: str,
    base_sha: str,
    prefix_store: Any,
    repo: str | Path,
    git_version_value: str | None = None,
    integration_semantics: Mapping[str, Any] | None = None,
) -> tuple[PrefixState, ...]:
    """Return the longest compatible recorded contiguous prefix for ``order``."""
    if not order or prefix_store is None or not snapshot_digest:
        return ()
    repo_path = Path(repo)
    version = git_version_value or git_version(repo_path)
    overrides = dict(integration_semantics or {})
    keys: dict[int, str] = {}
    for length in range(1, len(order) + 1):
        heads = tuple(head_sha for _, head_sha in order[:length])
        keys[length] = prefix_key(
            snapshot_digest,
            heads,
            base_sha=base_sha,
            git_version=version,
            integration_semantics=overrides,
        )
    try:
        by_key = {
            state.key: state for state in prefix_store.list_prefixes(snapshot_digest)
        }
    except Exception:
        return ()
    selected = 0
    for length in range(len(order), 0, -1):
        state = by_key.get(keys[length])
        if state is not None and _prefix_state_compatible(
            state,
            key=keys[length],
            snapshot_digest=snapshot_digest,
            base_sha=base_sha,
            order=order,
            length=length,
        ):
            selected = length
            break
    if selected == 0:
        return ()
    states: list[PrefixState] = []
    for length in range(1, selected + 1):
        state = by_key.get(keys[length])
        if state is None or not _prefix_state_compatible(
            state,
            key=keys[length],
            snapshot_digest=snapshot_digest,
            base_sha=base_sha,
            order=order,
            length=length,
        ):
            return ()
        loaded = _load_valid_prefix(prefix_store, keys[length], repo_path, state.tree)
        if loaded is None:
            return ()
        states.append(loaded)
    return tuple(states)


def integrate(
    repo: Path,
    worktree: Path,
    base_sha: str,
    order: tuple[tuple[str, str], ...],
    *,
    snapshot_digest: str = "",
    prefix_store: Any | None = None,
    reuse_prefix: bool = True,
    git_version_value: str | None = None,
    integration_semantics: Mapping[str, Any] | None = None,
) -> IntegrationResult:
    """Merge ``order`` ([(pr_id, sha)]) sequentially on top of ``base_sha``.

    Integration stops at the first conflicting step: a candidate whose intermediate states do
    not all merge is not admissible under either policy, so there is nothing to gain from
    continuing. When an ordered prefix has been recorded and its objects still exist, the
    disposable worktree is checked out at that prefix commit and only the remaining suffix is
    merged. Any missing object, incompatible key or dirty worktree falls back to a cold
    integration from the pinned base. The states recorded before the conflict are returned with
    the candidate.
    """
    states: list[IntegrationState] = []
    last_conflicts: list[str] = []
    reused_steps = 0
    merge_count = 0
    version = git_version_value or git_version(repo)
    semantics = {**DEFAULT_INTEGRATION_SEMANTICS, **dict(integration_semantics or {})}
    can_persist = prefix_store is not None and bool(snapshot_digest) and reuse_prefix

    if reuse_prefix and prefix_store is not None and snapshot_digest and order:
        if _worktree_is_clean(worktree):
            reusable = find_reusable_prefix(
                order,
                snapshot_digest=snapshot_digest,
                base_sha=base_sha,
                prefix_store=prefix_store,
                repo=repo,
                git_version_value=version,
                integration_semantics=semantics,
            )
            if reusable:
                try:
                    run_git(["checkout", "--detach", reusable[-1].commit], worktree)
                except GitError:
                    reusable = ()
                else:
                    reused_steps = len(reusable)
                    for index, stored in enumerate(reusable, start=1):
                        pr_id, head_sha = order[index - 1]
                        states.append(
                            IntegrationState(
                                step=index,
                                pr_id=pr_id,
                                head_sha=head_sha,
                                ok=True,
                                commit=stored.commit,
                                tree=stored.tree,
                            )
                        )
        if not reused_steps:
            _reset_worktree_for_cold_integration(repo, worktree, base_sha)
    else:
        _reset_worktree_for_cold_integration(repo, worktree, base_sha)

    def persist_success(step_state: IntegrationState) -> None:
        if not can_persist or not step_state.ok or not step_state.commit or not step_state.tree:
            return
        prefix_ids = tuple(pr_id for pr_id, _ in order[: step_state.step])
        prefix_heads = tuple(head_sha for _, head_sha in order[: step_state.step])
        key = prefix_key(
            snapshot_digest,
            prefix_heads,
            base_sha=base_sha,
            git_version=version,
            integration_semantics=semantics,
        )
        stored = PrefixState(
            key=key,
            snapshot_digest=snapshot_digest,
            base_sha=base_sha,
            ordered_ids=prefix_ids,
            ordered_heads=prefix_heads,
            commit=step_state.commit,
            tree=step_state.tree,
            step=step_state.step,
            git_version=version,
            integration_semantics=dict(semantics),
            repo_path=str(Path(repo).resolve()),
        )
        with contextlib.suppress(Exception):
            prefix_store.save_prefix(stored, repo)

    def interrupted_result(
        index: int, pr_id: str, head_sha: str, message: str, returncode: int | None
    ) -> IntegrationResult:
        with contextlib.suppress(GitError, subprocess.TimeoutExpired):
            run_git(["merge", "--abort"], worktree, check=False)
        states.append(IntegrationState(
            step=index, pr_id=pr_id, head_sha=head_sha, ok=False,
            message=message[:2000], returncode=returncode,
        ))
        try:
            final_head = head_of(worktree)
            tree = run_git(["rev-parse", f"{final_head}^{{tree}}"], worktree, check=False)
            tree_sha = tree.stdout.strip() if tree.returncode == 0 else None
        except GitError:
            final_head, tree_sha = head_sha, None
        return IntegrationResult(
            states=tuple(states),
            worktree=worktree,
            head_sha=final_head,
            tree_sha=tree_sha,
            conflict_files=tuple(last_conflicts),
            detail=message,
            status=IntegrationStatus.INTERRUPTED,
            returncode=returncode,
            reused_steps=reused_steps,
            merge_count=merge_count,
        )

    for index, (pr_id, head_sha) in enumerate(
        order[reused_steps:], start=reused_steps + 1
    ):
        merge_count += 1
        try:
            merge = run_git(
                [
                    "merge",
                    "--no-ff",
                    "-m",
                    f"rco: integrate {pr_id} ({head_sha[:12]})",
                    head_sha,
                ],
                worktree,
                check=False,
                env={"GIT_MERGE_AUTOEDIT": "no"},
            )
        except (GitInterrupted, subprocess.TimeoutExpired, TimeoutError) as exc:
            return interrupted_result(
                index, pr_id, head_sha,
                f"merge integrating {pr_id} was interrupted: {exc}", None,
            )
        if merge.returncode < 0:
            return interrupted_result(
                index, pr_id, head_sha,
                f"git merge integrating {pr_id} was interrupted by signal {-merge.returncode}",
                merge.returncode,
            )
        commit = run_git(["rev-parse", "HEAD"], worktree, check=False)
        if merge.returncode == 0:
            # Record the intermediate tree too: a prefix failure is reported against *that* tree,
            # and recomputing it later would mean trusting a commit that may have been reparented.
            step_tree = run_git(
                ["rev-parse", f"{commit.stdout.strip()}^{{tree}}"], worktree, check=False
            )
            step_state = IntegrationState(
                step=index,
                pr_id=pr_id,
                head_sha=head_sha,
                ok=True,
                commit=commit.stdout.strip(),
                tree=step_tree.stdout.strip() if step_tree.returncode == 0 else None,
            )
            states.append(step_state)
            persist_success(step_state)
            continue

        # Positive evidence of a conflict is an unmerged index entry. A non-zero merge without
        # one (missing object, permission error, full disk, rejected hook) proves nothing about
        # the candidate's trees, so it is an integration error rather than a conflict.
        try:
            conflict_output = run_git(
                ["diff", "--name-only", "--diff-filter=U"], worktree, check=False
            )  # exit != 0 means the probe could not run: not evidence of anything
        except (GitInterrupted, subprocess.TimeoutExpired, TimeoutError) as exc:
            return interrupted_result(
                index, pr_id, head_sha,
                f"conflict probe after merging {pr_id} was interrupted: {exc}",
                merge.returncode,
            )
        conflicts = tuple(
            line for line in conflict_output.stdout.splitlines() if line.strip()
        )
        message = (merge.stdout + merge.stderr).strip()
        # Free-text matching alone never creates conclusive evidence, so the decision rests on
        # the index: unmerged paths present, and the probe itself succeeding. Anything else --
        # including "cannot tell" -- fails closed to an integration error.
        is_conflict = conflict_output.returncode == 0 and bool(conflicts)
        last_conflicts = list(conflicts) or last_conflicts
        states.append(
            IntegrationState(
                step=index,
                pr_id=pr_id,
                head_sha=head_sha,
                ok=False,
                conflict_files=conflicts,
                message=message[:2000],
                returncode=merge.returncode,
            )
        )
        run_git(["merge", "--abort"], worktree, check=False)
        final_head = head_of(worktree)
        tree = run_git(["rev-parse", f"{final_head}^{{tree}}"], worktree, check=False)
        if is_conflict:
            detail = f"merge conflict integrating {pr_id}"
            status = IntegrationStatus.CONFLICT
        else:
            detail = (
                f"git merge integrating {pr_id} failed with exit {merge.returncode} and no "
                f"unmerged paths: {message[:300] or 'no diagnostic'}"
            )
            status = IntegrationStatus.ERROR
        return IntegrationResult(
            states=tuple(states),
            worktree=worktree,
            head_sha=final_head,
            tree_sha=tree.stdout.strip() if tree.returncode == 0 else None,
            conflict_files=tuple(last_conflicts),
            detail=detail,
            status=status,
            returncode=merge.returncode,
            reused_steps=reused_steps,
            merge_count=merge_count,
        )

    final_head = head_of(worktree)
    tree = run_git(["rev-parse", f"{final_head}^{{tree}}"], worktree, check=False)
    return IntegrationResult(
        states=tuple(states),
        worktree=worktree,
        head_sha=final_head,
        tree_sha=tree.stdout.strip() if tree.returncode == 0 else None,
        conflict_files=(),
        detail="",
        status=IntegrationStatus.OK,
        reused_steps=reused_steps,
        merge_count=merge_count,
    )

def verified_ref_name(
    *,
    snapshot_digest: str,
    candidate: Sequence[tuple[str, str]],
    evidence_identity: Mapping[str, Any],
    commit: str,
) -> str:
    """Name an exported candidate ref by its full identity and verified commit."""
    identity = digest(
        {
            "snapshot_digest": snapshot_digest,
            "candidate": [list(item) for item in candidate],
            "evidence_identity": dict(evidence_identity),
        }
    )
    return f"refs/rco/verified/{identity}-{commit}"


def export_ref(repo: Path, name: str, commit: str) -> str:
    """Record the verified candidate as an immutable local ref (never pushed or published).

    Creation is compare-and-create against the all-zero object name. Re-exporting the same
    commit succeeds idempotently; an existing ref pointing at a different commit is refused
    without overwriting it.
    """
    full = name if name.startswith("refs/") else f"refs/rco/{name}"
    resolved = resolve_commit(repo, commit)
    created = run_git(
        ["update-ref", full, resolved, "0" * len(resolved)], repo, check=False
    )
    if created.returncode == 0:
        return full
    existing = run_git(["rev-parse", "--verify", "--quiet", full], repo, check=False)
    if existing.returncode == 0:
        current = existing.stdout.strip()
        if current == resolved:
            return full
        raise GitError(
            f"export ref {full} already exists at {current}; refusing to overwrite it with "
            f"{resolved}: exported candidate refs are immutable"
        )
    raise GitError(
        f"cannot create export ref {full} at {resolved}: "
        f"{(created.stderr or created.stdout).strip()}"
    )


#: Ordered-prefix refs live in their own local namespace; nothing here is ever pushed.
PREFIX_REF_PREFIX = "refs/rco/prefix"

DEFAULT_INTEGRATION_SEMANTICS = {
    "merge_strategy": "no-ff",
    "merge_options": ["--no-ff"],
    "merge_autoedit": False,
    "commit_message": "rco: integrate {pr_id} ({head12})",
    "fixed_ident": dict(FIXED_IDENT),
}


def _normalise_heads(heads: Any) -> list[str]:
    items = heads.values() if isinstance(heads, Mapping) else heads
    result: list[str] = []
    for item in items:
        if isinstance(item, Mapping):
            item = item.get("sha") or item.get("head_sha") or ""
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            item = item[1] if re.fullmatch(r"[0-9a-f]{7,64}", str(item[1])) else item[0]
        result.append(str(getattr(item, "sha", item)))
    return result


def prefix_key(
    snapshot_digest: str = "",
    ordered_heads: Any = (),
    *,
    base_sha: str = "",
    git_version: str | None = None,
    integration_semantics: Mapping[str, Any] | None = None,
    repo: str | Path | None = None,
) -> str:
    """Content-addressed, order-sensitive key over snapshot, ordered heads, Git and semantics."""
    version = git_version if git_version is not None else _query_git_version(repo)
    return digest({
        "schema": 1,
        "snapshot_digest": str(snapshot_digest or ""),
        "base_sha": str(base_sha or ""),
        "ordered_heads": _normalise_heads(ordered_heads),
        "git_version": str(version),
        "integration_semantics": {
            **DEFAULT_INTEGRATION_SEMANTICS, **dict(integration_semantics or {})
        },
    })


def object_exists(repo: str | Path, sha: str, kind: str | None = None) -> bool:
    if not sha:
        return False
    spec = f"{sha}^{{{kind}}}" if kind else sha
    return run_git(["cat-file", "-e", spec], repo, check=False).returncode == 0


def commit_exists(repo: str | Path, commit: str) -> bool:
    return object_exists(repo, commit, "commit")


def tree_exists(repo: str | Path, tree: str) -> bool:
    return object_exists(repo, tree, "tree")


def prefix_ref_name(key: str) -> str:
    if key.startswith("refs/") and not key.startswith(f"{PREFIX_REF_PREFIX}/"):
        raise GitError(f"prefix ref must live under {PREFIX_REF_PREFIX}/: {key}")
    return key if key.startswith("refs/") else f"{PREFIX_REF_PREFIX}/{key}"


def export_prefix_ref(repo: str | Path, key: str, commit: str) -> str:
    return export_ref(Path(repo), prefix_ref_name(key), commit)


def list_prefix_refs(repo: str | Path) -> list[tuple[str, str]]:
    done = run_git(
        ["for-each-ref", "--format=%(refname)%09%(objectname)", f"{PREFIX_REF_PREFIX}/*"],
        repo, check=False,
    )
    entries = [line.partition("\t") for line in done.stdout.splitlines() if line.strip()]
    return sorted((name.strip(), sha.strip()) for name, _, sha in entries)


def gc_prefix_refs(
    repo: str | Path,
    live_keys: Iterable[str] = (),
    max_delete: int = 100,
    *,
    live_refs: Iterable[str] = (),
) -> tuple[str, ...]:
    """Bounded compare-and-delete GC; live keys/refs and concurrent writes are never removed."""
    bound = max(0, int(max_delete))
    protected = {prefix_ref_name(str(item)) for item in (*live_keys, *live_refs)}
    deleted: list[str] = []
    for ref, sha in list_prefix_refs(repo):
        if len(deleted) >= bound:
            break
        if ref in protected:
            continue
        if run_git(["update-ref", "-d", ref, sha], repo, check=False).returncode == 0:
            deleted.append(ref)
    return tuple(deleted)


def export_bundle(repo: Path, destination: Path, ref: str) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    run_git(["bundle", "create", str(destination), ref], repo)
    return destination


@timed("object_integration")
def integrate_objects(
    repo: Path,
    worktree: Path,
    base_sha: str,
    order: tuple[tuple[str, str], ...],
) -> IntegrationResult | None:
    """Speculatively build a clean --no-ff history without checking out intermediates.

    Return None on a conflict, unsupported Git, unexpected output or other uncertainty.
    Only the worktree engine can certify a negative outcome. Do not write prefix refs.
    """
    oid = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
    if not order or not oid.fullmatch(base_sha):
        return None
    current = base_sha
    states = []
    try:
        for index, (pr, head) in enumerate(order, 1):
            if not oid.fullmatch(head):
                return None
            ancestor = run_git(["merge-base", "--is-ancestor", head, current], repo, check=False)
            if ancestor.returncode == 0:
                # git merge --no-ff still leaves HEAD alone for an already included head.
                tree = run_git(["rev-parse", f"{current}^{{tree}}"], repo).stdout.strip()
            elif ancestor.returncode == 1:
                tree = run_git(["merge-tree", "--write-tree", current, head], repo).stdout.strip()
                if not oid.fullmatch(tree):
                    return None
                message = f"rco: integrate {pr} ({head[:12]})"
                current = run_git(
                    ["commit-tree", tree, "-p", current, "-p", head, "-m", message], repo
                ).stdout.strip()
            else:
                return None
            if not oid.fullmatch(current) or not oid.fullmatch(tree):
                return None
            states.append(IntegrationState(index, pr, head, True, current, tree))
    except GitInterrupted:
        raise
    except (GitError, UnicodeError):
        return None
    return IntegrationResult(tuple(states), worktree, current, states[-1].tree)
