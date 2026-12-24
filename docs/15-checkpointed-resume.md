# Checkpointed resume

`docs/06-runtime-state.md` requires that a run "resume from durable checkpoints without repeating
finished evaluations unnecessarily". Until this change, `resume` was an alias for `optimize` over
the same output directory: the snapshot and conclusive evidence came back from the cache, but the
search replayed its proposal sequence from the beginning. Two runs of budget 12 therefore produced
12 evaluations *in total*, not 12 more than the first — a resumed benchmark rerun measured a
different search from the one it was compared against.

This document describes the mechanism, the identity rule that makes it correct, and what it does
not fix.

## What is persisted

Progress lives in the `search_progress` table in the same SQLite database as snapshots and
evaluations:

| column | meaning |
| --- | --- |
| `run_id` | `run_key(snapshot_digest, resume_digest)` |
| `snapshot_digest` | the snapshot the search ran against |
| `config_digest` | the full configuration digest, for audit |
| `phase` | the step that spent the last evaluation (`greedy:small_first`, `repair_by_inclusion:9`, …) |
| `payload` | the observation list plus bounds and counters |

The unit is the **observation**: one evaluated ordered candidate, its outcome, and whether it came
from the evidence cache. `SearchProgress` in `src/rco/optimization.py` holds them. The payload is
versioned (`schema_version`, currently 2) and records `environment_digest`, `journal`,
`replay_cursor`, deterministic `frontier` and `stop_reason`. The journal is appended at each
evaluation boundary: an entry is `pending` after budget reservation and `committed` once its
outcome and evidence reference are known. Pending entries are never replayed; resume retries them,
so in-flight work is at-least-once and a crash restarts from the last committed prefix.

Recording *proposals* would not work. A proposal is derived from observations, and the whole-set
probe, delta debugging and each greedy step consume budget of their own, so the proposal sequence
alone does not say which evaluations were spent. Recording observations does: the search is
deterministic given (snapshot, configuration, observations) and consults no wall clock or thread
completion order, so replaying them reconstructs the exact state the interrupted run was in.

## Why replay is exact by construction

`adaptive_search` wraps the caller's `evaluate` in a function that first asks the checkpoint. If the
next recorded observation matches the candidate being evaluated, it is answered from the record and
the real evaluator is not called. Everything downstream — the observation list, the evaluated-set
bookkeeping, the counters, the bound derivation — is rebuilt by the ordinary code path rather than
by a separate restore routine.

Replayed calls still consume budget. The budget bounds how far the search goes, and a replayed step
is a step it already took; counting only fresh work would let a resumed run overshoot its budget by
exactly the number of replayed steps. Execution cost is reported separately (`replayed` and
`executed`), so a long resume is not presented as expensive when it only re-read its own record.

If a recorded observation does not match the candidate being evaluated, replay fails closed
(`CheckpointError`): an explicit new run (`--new-run` or `resume=False`) is required. That can only
happen if the checkpoint belongs to a different question, which the identity rule prevents.

## Identity excludes the budget

`RunConfig.resume_digest()` is `config_digest()` without `max_evaluations` and
`wall_clock_seconds`. Both bound how *long* a search runs, not what it searches, and a resume exists
to raise them. Keying progress on the plain configuration digest makes "run 12, then continue to
24" fail to find the checkpoint that "run 12" left behind — the first implementation did exactly
that, and the tests caught it. The budget actually used is stored inside the checkpoint payload.

Ordering, verification policy, relations and the seed all remain in the digest. Resuming a
`canonical` run under `permutation` starts a fresh search, because the observation list answers
questions about a different candidate set (ADR-013).

## Lifecycle

- Every run tracks progress, not only a run started with `resume`. Whether a run exhausts its budget
  is unknown until it does, and a run that stops short must leave something to continue.
- The journal is written as evaluations commit; deadline and cancellation stops keep the
  checkpoint with `stop_reason` (`deadline`, `cancelled`, `interrupted`).
- A run that finishes (`OPTIMAL`, `FEASIBLE`, `INFEASIBLE`) clears it: there is nothing to continue.
- `resume` reuses the pinned snapshot stored with the checkpoint rather than resnapshotting a moved
  queue; missing snapshot objects fail actionably and `--new-run` starts fresh.
- Each output directory is locked by `run.lock`; worktrees use `worktrees/<run_id[:16]>`.
- `resume` without a checkpoint behaves like `optimize` with that budget and reports
  `resumed: false`.

`--max-evaluations` keeps one meaning in both commands: the size of the whole search.

## Measured behaviour

Interactions demo fixture, `mode: budgeted`, `ordering: canonical`, `workers: 1`:

| run | logical | physical | cache | replayed | status | selected | wall clock |
| --- | --- | --- | --- | --- | --- | --- | --- |
| budget 12 | 12 | 9 | 3 | 0 | `BUDGET_EXHAUSTED` | `1, 3` | 1.7 s |
| resume to 24 | 24 | 5 | 7 | 12 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` | 1.2 s |
| uninterrupted 24 | 24 | 14 | 10 | 0 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` | 2.3 s |

The split run and the uninterrupted run agree on selected set, status and logical evaluation count
(24). The resumed invocation executed 5 physical evaluations against 14 for the whole run, because
12 of its 24 reservations were answered from the checkpoint. The budget is now a hard ceiling on
logical reservations (ADR-020): budget 12 reserves 12, not 14.

## Tests

`tests/test_resume.py`, 10 tests (13 cases; one is parametrised over four split points) over the
real Git fixtures:

- an exhausted run persists its checkpoint, with the phase, the spend and the bounds;
- a finished run clears it;
- `resume` spends new budget instead of re-walking (`resumed_from`, `executed > 0`);
- split at budgets 4, 8, 12 and 20 all equal one uninterrupted run of 24, in selected set, status
  and evaluation count;
- a changed ordering does not resume another run's progress;
- resuming after a finished run reports `resumed: false` and replays nothing;
- the report separates `replayed` from `executed` and they add up to the total;
- exact mode writes no checkpoint; a wall-clock stop keeps one with `stop_reason == "deadline"`;
- a crash resumes committed entries and retries pending ones; newer schema/mismatch fail closed.

## Scope

Adaptive (`mode: budgeted`) search is what this change covers, which is the mode the operator chose
to scope: the optimizer's proposal state, not mid-batch evaluation state.

## Limits

- **Exact mode does not checkpoint.** `exhaustive_search` honours its budget and the deadline and
  returns a partial bound when either stops it, but it takes no `progress` object: a resumed exact
  run would restart from the top cardinality level. A run in `mode: exact` therefore never becomes
  resumable, and an exhausted exact run clears any stale checkpoint.
- **Mid-batch evaluation state.** Exact mode evaluates a whole cardinality level as one batch. Even
  if it did checkpoint, interrupting inside a batch would repeat that batch. Adaptive mode evaluates
  one candidate at a time, so this does not affect it.
- **Interrupted work is at-least-once.** A pending evaluation is retried on resume; its prior
  partial execution is assumed possible rather than proven absent.
- **Beam and local-search variants.** Still open in M2, and they will need to checkpoint through the
  same interface rather than inventing a second one.
