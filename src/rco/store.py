"""SQLite persistence for snapshots, evaluations, merge states and optimizer checkpoints.

Cache identity is explicit and composite: base SHA and PR SHAs (snapshot digest), ordered
candidate, ordering policy, verification policy, and the verification environment digest.
Evidence produced under a different identity is never reused.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

from rco.git_ops import GitError, commit_exists, export_prefix_ref, run_git, tree_exists
from rco.models import Evaluation, PrefixEvidence, PrefixState, Snapshot, digest
from rco.profiling import timed

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_digest TEXT PRIMARY KEY,
    repo_identity   TEXT NOT NULL,
    base_sha        TEXT NOT NULL,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluations (
    cache_key        TEXT PRIMARY KEY,
    snapshot_digest  TEXT NOT NULL,
    candidate_key    TEXT NOT NULL,
    outcome          TEXT NOT NULL,
    conclusive       INTEGER NOT NULL,
    evidence_schema_version INTEGER NOT NULL,
    payload          TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id          TEXT PRIMARY KEY,
    snapshot_digest TEXT NOT NULL,
    config_digest   TEXT NOT NULL,
    status          TEXT NOT NULL,
    payload         TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS evaluations_snapshot ON evaluations(snapshot_digest);

CREATE TABLE IF NOT EXISTS search_progress (
    run_id          TEXT PRIMARY KEY,
    snapshot_digest TEXT NOT NULL,
    config_digest   TEXT NOT NULL,
    phase           TEXT NOT NULL,
    payload         TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine (
    cache_key        TEXT PRIMARY KEY,
    snapshot_digest  TEXT NOT NULL,
    candidate_key    TEXT NOT NULL,
    observed_outcome TEXT NOT NULL,
    reason           TEXT NOT NULL,
    payload          TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prefix_states (
    prefix_key       TEXT PRIMARY KEY,
    snapshot_digest  TEXT NOT NULL,
    base_sha         TEXT NOT NULL,
    ordered_ids      TEXT NOT NULL,
    ordered_heads    TEXT NOT NULL,
    step             INTEGER NOT NULL,
    commit_sha       TEXT NOT NULL,
    tree_sha         TEXT NOT NULL,
    git_version      TEXT NOT NULL,
    semantics        TEXT NOT NULL,
    repo_path        TEXT NOT NULL,
    payload          TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS prefix_states_snapshot ON prefix_states(snapshot_digest);

CREATE TABLE IF NOT EXISTS prefix_evidence (
    cache_key                TEXT PRIMARY KEY,
    prefix_key               TEXT NOT NULL,
    snapshot_digest          TEXT NOT NULL,
    evidence_schema_version  INTEGER NOT NULL,
    payload                  TEXT NOT NULL,
    created_at               TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS prefix_evidence_snapshot ON prefix_evidence(snapshot_digest);
CREATE INDEX IF NOT EXISTS prefix_evidence_prefix ON prefix_evidence(prefix_key);
"""


def run_key(snapshot_digest: str, config_digest: str) -> str:
    """Identity of one run: the snapshot and the configuration, nothing else.

    Progress belongs to this pair. A changed verification policy or ordering changes the
    configuration digest, so progress recorded under one configuration is never resumed under
    another — the two runs would be answering different questions.
    """
    return digest({"snapshot": snapshot_digest, "config": config_digest})


def cache_key(
    *,
    snapshot_digest: str,
    candidate_key: str,
    ordering: str,
    policy: str,
    environment_digest: str,
) -> str:
    return digest(
        {
            "snapshot": snapshot_digest,
            "candidate": candidate_key,
            "ordering": ordering,
            "policy": policy,
            "environment": environment_digest,
        }
    )


def prefix_evidence_key(
    *, snapshot_digest: str, ordered_ids: Sequence[str],
    evidence_identity: Mapping[str, Any], prefix_key: str, tree: str,
    attempt: int | None = None,
) -> str:
    """Identity of one prefix gate verdict: full contract plus exact prefix key/tree."""
    return digest({
        "kind": "prefix-verification-evidence",
        "schema": 1,
        "snapshot_digest": snapshot_digest,
        "ordered_ids": list(ordered_ids),
        "prefix_key": prefix_key,
        "tree": tree,
        "attempt": attempt,
        "evidence_identity": dict(evidence_identity),
    })


def _prefix_object_valid(repo_path: str, commit: str, tree: str) -> bool:
    if not (commit_exists(repo_path, commit) and tree_exists(repo_path, tree)):
        return False
    resolved = run_git(["rev-parse", f"{commit}^{{tree}}"], repo_path, check=False)
    return resolved.returncode == 0 and resolved.stdout.strip() == tree


#: How long the WAL switch keeps retrying a concurrent opener's transient lock refusal.
_WAL_LOCK_TIMEOUT_S = 30.0


class Store:
    """Thin transactional wrapper around one SQLite database file.

    The connection is shared by worker threads, so access is serialised with a lock. SQLite
    writes are transactional, and the lock keeps statement interleaving predictable.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # Autocommit mode: every write is framed explicitly by ``_write``.
        self._conn = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.isolation_level = None
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._enable_wal()
            self._conn.executescript(SCHEMA)
        with self._write():
            self._migrate()

    def _enable_wal(self) -> None:
        """Switch the database to WAL, tolerating a concurrent opener's switch.

        SQLite's journal-mode change can return ``database is locked`` immediately (the busy
        timeout does not apply while another connection is changing the journal mode or holds
        the schema lock at a fresh-database open). Two ``Store`` instances opened at the same
        time on the same path would otherwise let one constructor fail the WAL pragma.
        Retry within the busy-timeout budget instead of giving up on the first refusal.
        """
        deadline = time.monotonic() + _WAL_LOCK_TIMEOUT_S
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if "database is locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        """Serialise and frame one logical write as an explicit transaction."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def _migrate(self) -> None:
        """Bring an existing database up to the current evidence schema.

        A database created before the schema-version column existed holds verdicts whose contract
        is unknown. They are stamped with version 0, which no read accepts, so they are ignored
        and re-computed rather than decoded under today's semantics.
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(evaluations)").fetchall()
        }
        if "evidence_schema_version" not in columns:
            self._conn.execute(
                "ALTER TABLE evaluations ADD COLUMN evidence_schema_version INTEGER NOT NULL "
                "DEFAULT 0"
            )

    # -- snapshots --------------------------------------------------------------------

    def save_snapshot(self, snapshot: Snapshot) -> None:
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO snapshots "
                "(snapshot_digest, repo_identity, base_sha, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    snapshot.snapshot_digest(),
                    snapshot.repo_identity,
                    snapshot.base_sha,
                    json.dumps(snapshot.to_dict()),
                    snapshot.created_at,
                ),
            )

    def load_snapshot(self, snapshot_digest: str) -> Snapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM snapshots WHERE snapshot_digest = ?", (snapshot_digest,)
            ).fetchone()
        return Snapshot.from_dict(json.loads(row["payload"])) if row else None

    # -- evaluations ------------------------------------------------------------------

    @timed("cache_lookup")
    def get_evaluation(self, cache: str) -> Evaluation | None:
        from rco.config import EVIDENCE_SCHEMA_VERSION

        with self._lock:
            if self._is_quarantined(cache):
                return None
            row = self._conn.execute(
                "SELECT payload, evidence_schema_version FROM evaluations WHERE cache_key = ?",
                (cache,),
            ).fetchone()
        if not row:
            return None
        if row["evidence_schema_version"] != EVIDENCE_SCHEMA_VERSION:
            return None
        payload = json.loads(row["payload"])
        return evaluation_from_dict(payload)

    @timed("cache_write")
    def put_evaluation(
        self, cache: str, snapshot_digest: str, evaluation: Evaluation
    ) -> bool:
        """Persist a verdict unless a fresh contradiction has quarantined its key.

        Returns ``True`` when written and ``False`` when refused because the key is
        quarantined. A quarantined key is lifted only by ``clear_quarantine`` after a fresh
        PASS reproduces the verdict.
        """
        from rco.config import EVIDENCE_SCHEMA_VERSION

        with self._write():
            if self._is_quarantined(cache):
                return False
            self._conn.execute(
                "INSERT OR REPLACE INTO evaluations (cache_key, snapshot_digest, "
                "candidate_key, outcome, conclusive, evidence_schema_version, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
                (
                    cache,
                    snapshot_digest,
                    evaluation.candidate.key(),
                    str(evaluation.outcome),
                    1 if evaluation.conclusive_failure or evaluation.passed else 0,
                    EVIDENCE_SCHEMA_VERSION,
                    json.dumps(evaluation.to_dict()),
                ),
            )
        return True

    # -- quarantine -------------------------------------------------------------------

    def _is_quarantined(self, cache: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM quarantine WHERE cache_key = ?", (cache,)
        ).fetchone()
        return row is not None

    def is_quarantined(self, cache: str) -> bool:
        with self._lock:
            return self._is_quarantined(cache)

    def quarantine(
        self,
        cache: str,
        snapshot_digest: str,
        evaluation: Evaluation,
        reason: str,
    ) -> None:
        """Quarantine a cache key whose recorded PASS a fresh recheck contradicted.

        The recorded row is kept for the audit trail but is no longer readable as evidence,
        and no new verdict may be written for the key until the quarantine is cleared. A single
        contradictory recheck is unresolved evidence, so quarantining never becomes a proven
        failure of the candidate.
        """
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO quarantine (cache_key, snapshot_digest, candidate_key, "
                "observed_outcome, reason, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
                (
                    cache,
                    snapshot_digest,
                    evaluation.candidate.key(),
                    str(evaluation.outcome),
                    reason,
                    json.dumps(evaluation.to_dict()),
                ),
            )

    def get_quarantine(self, cache: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT candidate_key, observed_outcome, reason, payload, created_at "
                "FROM quarantine WHERE cache_key = ?",
                (cache,),
            ).fetchone()
        if not row:
            return None
        return {
            "cache_key": cache,
            "candidate_key": row["candidate_key"],
            "observed_outcome": row["observed_outcome"],
            "reason": row["reason"],
            "payload": json.loads(row["payload"]),
            "created_at": row["created_at"],
        }

    def clear_quarantine(self, cache: str) -> None:
        with self._write():
            self._conn.execute("DELETE FROM quarantine WHERE cache_key = ?", (cache,))

    def count_evaluations(self, snapshot_digest: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM evaluations WHERE snapshot_digest = ?",
                (snapshot_digest,),
            ).fetchone()
        return int(row["n"]) if row else 0

    # -- runs -------------------------------------------------------------------------

    def save_run(
        self, run_id: str, snapshot_digest: str, config_digest: str, status: str, payload: dict
    ) -> None:
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO runs "
                "(run_id, snapshot_digest, config_digest, status, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    run_id,
                    snapshot_digest,
                    config_digest,
                    status,
                    json.dumps(payload, default=str),
                ),
            )

    # -- search progress --------------------------------------------------------------

    @timed("checkpoint")
    def save_checkpoint(
        self, run_id: str, snapshot_digest: str, config_digest: str, phase: str, payload: dict
    ) -> None:
        """Record where the search stopped, so a resume can continue instead of restarting."""
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO search_progress "
                "(run_id, snapshot_digest, config_digest, phase, payload, updated_at) "
                "VALUES (?, ?, ?, ?, ?, datetime('now'))",
                (
                    run_id,
                    snapshot_digest,
                    config_digest,
                    phase,
                    json.dumps(payload, default=str),
                ),
            )

    def load_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT phase, payload FROM search_progress WHERE run_id = ?", (run_id,)
            ).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload"])
        payload["phase"] = row["phase"]
        return payload

    def find_checkpoint(self, config_digest: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, snapshot_digest, phase, payload FROM search_progress "
                "WHERE config_digest = ? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (config_digest,)).fetchone()
        if not row:
            return None
        payload = json.loads(row["payload"])
        payload["phase"] = row["phase"]
        payload["snapshot_digest"] = row["snapshot_digest"]
        payload["run_id"] = row["run_id"]
        return payload

    def clear_checkpoint(self, run_id: str) -> None:
        with self._write():
            self._conn.execute("DELETE FROM search_progress WHERE run_id = ?", (run_id,))

    # -- ordered-prefix merge states -------------------------------------------------

    def save_prefix(self, state: PrefixState, repo: str | Path | None = None) -> PrefixState:
        """Persist one successful prefix's immutable commit/tree identity and local ref."""
        if not state.key or not state.commit or not state.tree:
            raise ValueError("a prefix state requires key, commit and tree identities")
        source = repo or state.repo_path
        repo_path = str(Path(source).resolve()) if source else ""
        if repo_path:
            if commit_exists(repo_path, state.commit) and tree_exists(repo_path, state.tree):
                with suppress(GitError):
                    export_prefix_ref(repo_path, state.key, state.commit)
            if repo_path != state.repo_path:
                state = replace(state, repo_path=repo_path)
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO prefix_states "
                "(prefix_key, snapshot_digest, base_sha, ordered_ids, ordered_heads, step, "
                "commit_sha, tree_sha, git_version, semantics, repo_path, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    state.key, state.snapshot_digest, state.base_sha,
                    json.dumps(list(state.ordered_ids)), json.dumps(list(state.ordered_heads)),
                    state.step, state.commit, state.tree, state.git_version,
                    json.dumps(state.integration_semantics, sort_keys=True, default=str),
                    state.repo_path, json.dumps(state.to_dict(), default=str), state.created_at,
                ),
            )
        return state

    def load_prefix(self, key: str, repo: str | Path | None = None) -> PrefixState | None:
        """Return a prefix only while its recorded commit and tree still exist in Git."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM prefix_states WHERE prefix_key = ?", (key,)
            ).fetchone()
        if not row:
            return None
        state = PrefixState.from_dict(json.loads(row["payload"]))
        repo_path = repo or state.repo_path or None
        if not repo_path or not (
            commit_exists(repo_path, state.commit)
            and (not state.tree or tree_exists(repo_path, state.tree))
        ):
            with self._write():
                self._conn.execute(
                    "DELETE FROM prefix_states WHERE prefix_key = ? AND commit_sha = ? "
                    "AND tree_sha = ?",
                    (key, state.commit, state.tree),
                )
                self._conn.execute(
                    "DELETE FROM prefix_evidence WHERE prefix_key = ?", (key,)
                )
            return None
        return state

    def delete_prefix(self, key: str) -> None:
        with self._write():
            self._conn.execute("DELETE FROM prefix_states WHERE prefix_key = ?", (key,))
            self._conn.execute("DELETE FROM prefix_evidence WHERE prefix_key = ?", (key,))

    def list_prefixes(self, snapshot_digest: str | None = None) -> tuple[PrefixState, ...]:
        query, params = "SELECT payload FROM prefix_states", ()
        if snapshot_digest is not None:
            query, params = query + " WHERE snapshot_digest = ?", (snapshot_digest,)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY created_at, rowid", params).fetchall()
        return tuple(PrefixState.from_dict(json.loads(row["payload"])) for row in rows)

    def gc_prefixes(
        self, live_keys: Iterable[str] = (), max_delete: int = 100
    ) -> tuple[str, ...]:
        """Delete at most max_delete non-live prefix rows; live keys are never removed."""
        bound = max(0, int(max_delete))
        live = {str(key) for key in live_keys}
        deleted: list[str] = []
        with self._write():
            rows = self._conn.execute(
                "SELECT prefix_key FROM prefix_states ORDER BY created_at, rowid"
            ).fetchall()
            for row in rows:
                if len(deleted) >= bound:
                    break
                if row["prefix_key"] not in live:
                    self._conn.execute(
                        "DELETE FROM prefix_states WHERE prefix_key = ?", (row["prefix_key"],)
                    )
                    deleted.append(row["prefix_key"])
        return tuple(deleted)

    def count_prefixes(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM prefix_states").fetchone()
        return int(row["n"]) if row else 0

    # -- prefix verification evidence -------------------------------------------------

    def save_prefix_evidence(
        self, evidence: PrefixEvidence, repo: str | Path | None = None,
    ) -> PrefixEvidence:
        """Persist a prefix gate verdict keyed by its full identity and exact object."""
        from rco.config import EVIDENCE_SCHEMA_VERSION

        if not evidence.key or not evidence.prefix_key or not evidence.tree:
            raise ValueError("prefix evidence requires key, prefix_key and tree identities")
        source = repo or evidence.repo_path
        repo_path = str(Path(source).resolve()) if source else ""
        if repo_path != evidence.repo_path:
            evidence = replace(evidence, repo_path=repo_path)
        with self._write():
            self._conn.execute(
                "INSERT OR REPLACE INTO prefix_evidence "
                "(cache_key, prefix_key, snapshot_digest, evidence_schema_version, "
                "payload, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    evidence.key, evidence.prefix_key, evidence.snapshot_digest,
                    EVIDENCE_SCHEMA_VERSION, json.dumps(evidence.to_dict(), default=str),
                    evidence.created_at,
                ),
            )
        return evidence

    def get_prefix_evidence(
        self, key: str, *, prefix_key: str | None = None, tree: str | None = None,
        repo: str | Path | None = None,
    ) -> PrefixEvidence | None:
        """Return a prefix verdict only for the exact identity and still-present object."""
        from rco.config import EVIDENCE_SCHEMA_VERSION

        with self._lock:
            row = self._conn.execute(
                "SELECT payload, evidence_schema_version FROM prefix_evidence "
                "WHERE cache_key = ?", (key,),
            ).fetchone()
        if not row or row["evidence_schema_version"] != EVIDENCE_SCHEMA_VERSION:
            return None
        evidence = PrefixEvidence.from_dict(json.loads(row["payload"]))
        if (prefix_key is not None and evidence.prefix_key != prefix_key) or (
            tree is not None and evidence.tree != tree
        ):
            return None
        source = repo or evidence.repo_path or ""
        repo_path = str(Path(source).resolve()) if source else ""
        if repo_path and not _prefix_object_valid(repo_path, evidence.commit, evidence.tree):
            self.invalidate_prefix_evidence(evidence.prefix_key)
            return None
        return evidence

    def invalidate_prefix_evidence(self, prefix_key: str) -> int:
        """Drop every cached verdict for a prefix whose object failed or went missing."""
        with self._write():
            cursor = self._conn.execute(
                "DELETE FROM prefix_evidence WHERE prefix_key = ?", (prefix_key,)
            )
        return int(cursor.rowcount or 0)

    def list_prefix_evidence(
        self, snapshot_digest: str | None = None
    ) -> tuple[PrefixEvidence, ...]:
        query, params = "SELECT payload FROM prefix_evidence", ()
        if snapshot_digest is not None:
            query, params = query + " WHERE snapshot_digest = ?", (snapshot_digest,)
        with self._lock:
            rows = self._conn.execute(query + " ORDER BY created_at, rowid", params).fetchall()
        return tuple(PrefixEvidence.from_dict(json.loads(row["payload"])) for row in rows)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def evaluation_from_dict(payload: dict[str, Any]) -> Evaluation:
    from rco.models import Candidate, Outcome, StepResult

    candidate = Candidate(tuple(payload["candidate"]["ordered_ids"]))
    return Evaluation(
        candidate=candidate,
        outcome=Outcome(payload["outcome"]),
        duration_ms=payload.get("duration_ms", 0),
        from_cache=payload.get("from_cache", False),
        attempt=payload.get("attempt", 1),
        merge_states=tuple(payload.get("merge_states", ())),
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
        tree_sha=payload.get("tree_sha"),
        result_sha=payload.get("result_sha"),
        detail=payload.get("detail", ""),
        worktree=payload.get("worktree"),
        # Absent in records written before the field existed: an old record made no prefix claim,
        # and ``()`` says exactly that rather than inventing one.
        failed_prefix=tuple(payload.get("failed_prefix") or ()),
        failed_prefix_step=payload.get("failed_prefix_step"),
        # Absent in records written before the field existed: an old record did not state its
        # per-attempt outcomes, and ``()`` says exactly that rather than inventing one.
        attempt_outcomes=tuple(payload.get("attempt_outcomes") or ()),
    )
