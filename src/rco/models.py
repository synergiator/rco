"""Typed, serializable domain contracts.

Everything the optimizer, the integration engine and the reporting layer exchange is defined
here. Nothing in this module touches Git, containers, SQLite or the CLI.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = 1


class Outcome(StrEnum):
    """Verification outcome of one ordered candidate."""

    PASS = "PASS"
    MERGE_CONFLICT = "MERGE_CONFLICT"
    BUILD_FAILURE = "BUILD_FAILURE"
    TEST_FAILURE = "TEST_FAILURE"
    TIMEOUT = "TIMEOUT"
    INFRASTRUCTURE_FAILURE = "INFRASTRUCTURE_FAILURE"
    FLAKY = "FLAKY"
    UNRESOLVED = "UNRESOLVED"


#: Failures that are evidence about the candidate itself. Only these may inform a proof.
CONCLUSIVE_FAILURES = frozenset(
    {Outcome.MERGE_CONFLICT, Outcome.BUILD_FAILURE, Outcome.TEST_FAILURE}
)

#: Outcomes that must never be treated as evidence of infeasibility.
INCONCLUSIVE_OUTCOMES = frozenset(
    {Outcome.TIMEOUT, Outcome.INFRASTRUCTURE_FAILURE, Outcome.FLAKY, Outcome.UNRESOLVED}
)


class Status(StrEnum):
    """Search status, reported separately from verification outcome."""

    OPTIMAL = "OPTIMAL"
    FEASIBLE = "FEASIBLE"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    INFEASIBLE = "INFEASIBLE"
    UNKNOWN = "UNKNOWN"


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def digest(payload: Any) -> str:
    """Stable SHA-256 over a JSON-serializable payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PullRequest:
    """One candidate change, pinned to an immutable commit."""

    id: str
    ref: str
    sha: str
    title: str = ""
    changed_files: tuple[str, ...] = ()
    changed_lines: int = 0
    draft: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ref": self.ref,
            "sha": self.sha,
            "title": self.title,
            "changed_files": list(self.changed_files),
            "changed_lines": self.changed_lines,
            "draft": self.draft,
        }


@dataclass(frozen=True, slots=True)
class Exclusion:
    """A PR that is known but not part of the search population."""

    id: str
    ref: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "ref": self.ref, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Immutable view of a repository at a pinned base commit."""

    repo_path: str
    repo_identity: str
    base_ref: str
    base_sha: str
    prs: tuple[PullRequest, ...]
    total_open_prs: int
    git_version: str
    created_at: str = field(default_factory=utc_now)
    excluded: tuple[Exclusion, ...] = ()
    schema_version: int = SCHEMA_VERSION

    @property
    def by_id(self) -> dict[str, PullRequest]:
        return {pr.id: pr for pr in self.prs}

    @property
    def canonical_ids(self) -> tuple[str, ...]:
        """Canonical, documented order: manifest order (provider order, then id)."""
        return tuple(pr.id for pr in self.prs)

    def canonical(self, ids: Any) -> tuple[str, ...]:
        """Sort a subset into canonical order."""
        rank = {pr_id: index for index, pr_id in enumerate(self.canonical_ids)}
        unique = sorted(set(ids), key=lambda candidate: rank.get(candidate, len(rank)))
        unknown = [candidate for candidate in unique if candidate not in rank]
        if unknown:
            raise KeyError(f"unknown PR ids: {unknown}")
        return tuple(unique)

    def snapshot_digest(self) -> str:
        return digest(
            {
                "base_sha": self.base_sha,
                "prs": [(pr.id, pr.sha) for pr in self.prs],
                "schema_version": self.schema_version,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_path": self.repo_path,
            "repo_identity": self.repo_identity,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "total_open_prs": self.total_open_prs,
            "git_version": self.git_version,
            "created_at": self.created_at,
            "prs": [pr.to_dict() for pr in self.prs],
            "excluded": [item.to_dict() for item in self.excluded],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Snapshot:
        return cls(
            repo_path=payload["repo_path"],
            repo_identity=payload["repo_identity"],
            base_ref=payload["base_ref"],
            base_sha=payload["base_sha"],
            total_open_prs=payload["total_open_prs"],
            git_version=payload["git_version"],
            created_at=payload["created_at"],
            prs=tuple(
                PullRequest(
                    id=item["id"],
                    ref=item["ref"],
                    sha=item["sha"],
                    title=item.get("title", ""),
                    changed_files=tuple(item.get("changed_files", ())),
                    changed_lines=item.get("changed_lines", 0),
                    draft=item.get("draft", False),
                )
                for item in payload["prs"]
            ),
            excluded=tuple(
                Exclusion(id=item["id"], ref=item["ref"], reason=item["reason"])
                for item in payload.get("excluded", ())
            ),
            schema_version=payload.get("schema_version", SCHEMA_VERSION),
        )


@dataclass(frozen=True, slots=True)
class PrefixState:
    """Immutable identity of one successful integration prefix (never a worktree/artifact)."""

    key: str
    snapshot_digest: str = ""
    base_sha: str = ""
    ordered_ids: tuple[str, ...] = ()
    ordered_heads: tuple[str, ...] = ()
    commit: str = ""
    tree: str = ""
    step: int = 0
    git_version: str = ""
    integration_semantics: dict[str, Any] = field(default_factory=dict)
    repo_path: str = ""
    created_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key, "snapshot_digest": self.snapshot_digest,
            "base_sha": self.base_sha, "ordered_ids": list(self.ordered_ids),
            "ordered_heads": list(self.ordered_heads), "commit": self.commit,
            "tree": self.tree, "step": self.step, "git_version": self.git_version,
            "integration_semantics": self.integration_semantics,
            "repo_path": self.repo_path, "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PrefixState:
        return cls(
            key=str(payload["key"]),
            snapshot_digest=str(payload.get("snapshot_digest", "")),
            base_sha=str(payload.get("base_sha", "")),
            ordered_ids=tuple(payload.get("ordered_ids", ())),
            ordered_heads=tuple(payload.get("ordered_heads", ())),
            commit=str(payload.get("commit", "")),
            tree=str(payload.get("tree", "")),
            step=int(payload.get("step", 0)),
            git_version=str(payload.get("git_version", "")),
            integration_semantics=dict(payload.get("integration_semantics", {})),
            repo_path=str(payload.get("repo_path", "")),
            created_at=str(payload.get("created_at", utc_now())),
        )


@dataclass(frozen=True, slots=True)
class Candidate:
    """An ordered sequence of PR identities."""

    ordered_ids: tuple[str, ...]

    def key(self) -> str:
        return "|".join(self.ordered_ids) if self.ordered_ids else "<empty>"

    def to_dict(self) -> dict[str, Any]:
        return {"ordered_ids": list(self.ordered_ids), "key": self.key()}


@dataclass(frozen=True, slots=True)
class StepResult:
    """One executed gate command.

    ``exit_code`` is what the command returned, or ``None`` when it never ran. The remaining
    fields separate states that share or lack an exit code: a timed-out step is recorded as such
    rather than by the convention that exit status 124 means timeout, and a step killed by a
    signal is visible as a negative ``exit_code`` instead of being a candidate failure.
    """

    name: str
    category: str
    command: str
    exit_code: int | None
    duration_ms: int
    log_tail: str = ""
    #: The verifier's own timeout fired. Distinct from a command that returned 124.
    timed_out: bool = False
    #: The command could not be started at all (an OSError, or a transport failure).
    start_failed: bool = False
    #: Non-fatal operational warnings (for example cleanup failures); never changes the outcome.
    warnings: tuple[str, ...] = ()

    @property
    def signalled(self) -> bool:
        """True when a signal terminated the command: the environment killed it."""
        return self.exit_code is not None and self.exit_code < 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "command": self.command,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "log_tail": self.log_tail,
            "timed_out": self.timed_out,
            "start_failed": self.start_failed,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True, slots=True)
class Evaluation:
    """The result of integrating and verifying one ordered candidate."""

    candidate: Candidate
    outcome: Outcome
    duration_ms: int
    from_cache: bool = False
    attempt: int = 1
    merge_states: tuple[dict[str, Any], ...] = ()
    steps: tuple[StepResult, ...] = ()
    tree_sha: str | None = None
    result_sha: str | None = None
    detail: str = ""
    worktree: str | None = None
    #: Under ``incremental``, the ordered prefix whose gates failed, and nothing more. The
    #: ``candidate`` stays the order that was requested: a prefix failure is evidence about that
    #: exact request, and naming the prefix as the candidate would let a verdict about (1,2,3) be
    #: replayed as a verdict about (1,2).
    failed_prefix: tuple[str, ...] = ()
    #: Step index and gate detail of the failing prefix, when one failed.
    failed_prefix_step: int | None = None
    #: Outcome of every attempt in order. A single attempt is ``("PASS",)`` or similar; a
    #: disagreement across attempts is ``("PASS", "TEST_FAILURE")`` and the overall outcome is
    #: ``FLAKY``. Empty only on records written before the field existed.
    attempt_outcomes: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.outcome is Outcome.PASS

    @property
    def conclusive_failure(self) -> bool:
        return self.outcome in CONCLUSIVE_FAILURES

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate": self.candidate.to_dict(),
            "outcome": str(self.outcome),
            "duration_ms": self.duration_ms,
            "from_cache": self.from_cache,
            "attempt": self.attempt,
            "merge_states": list(self.merge_states),
            "steps": [step.to_dict() for step in self.steps],
            "tree_sha": self.tree_sha,
            "result_sha": self.result_sha,
            "detail": self.detail,
            "worktree": self.worktree,
            "failed_prefix": list(self.failed_prefix),
            "failed_prefix_step": self.failed_prefix_step,
            "attempt_outcomes": list(self.attempt_outcomes),
        }


@dataclass(frozen=True, slots=True)
class PrefixEvidence:
    """A cached gate verdict for one exact, immutable ordered-prefix object.

    Verification evidence is not a merge state: the commit and tree are the object the gates ran
    against, while the key packs the full verification contract and the exact prefix identity.
    """

    key: str
    prefix_key: str
    snapshot_digest: str
    commit: str
    tree: str
    ordered_ids: tuple[str, ...] = ()
    outcome: Outcome = Outcome.UNRESOLVED
    steps: tuple[StepResult, ...] = ()
    detail: str = ""
    duration_ms: int = 0
    repo_path: str = ""
    created_at: str = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "prefix_key": self.prefix_key,
            "snapshot_digest": self.snapshot_digest,
            "commit": self.commit,
            "tree": self.tree,
            "ordered_ids": list(self.ordered_ids),
            "outcome": str(self.outcome),
            "steps": [step.to_dict() for step in self.steps],
            "detail": self.detail,
            "duration_ms": self.duration_ms,
            "repo_path": self.repo_path,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> PrefixEvidence:
        return cls(
            key=str(payload["key"]),
            prefix_key=str(payload["prefix_key"]),
            snapshot_digest=str(payload.get("snapshot_digest", "")),
            commit=str(payload.get("commit", "")),
            tree=str(payload.get("tree", "")),
            ordered_ids=tuple(payload.get("ordered_ids", ())),
            outcome=Outcome(payload["outcome"]),
            steps=tuple(
                StepResult(
                    name=step["name"],
                    category=step["category"],
                    command=step["command"],
                    exit_code=step.get("exit_code"),
                    duration_ms=step.get("duration_ms", 0),
                    log_tail=step.get("log_tail", ""),
                    timed_out=bool(step.get("timed_out", False)),
                    start_failed=bool(step.get("start_failed", False)),
                    warnings=tuple(step.get("warnings") or ()),
                )
                for step in payload.get("steps", ())
            ),
            detail=str(payload.get("detail", "")),
            duration_ms=int(payload.get("duration_ms", 0)),
            repo_path=str(payload.get("repo_path", "")),
            created_at=str(payload.get("created_at", utc_now())),
        )
