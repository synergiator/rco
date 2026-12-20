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
from the evidence cache. `SearchProgress` in `src/rco/optimization.py` holds them.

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

If a recorded observation does not match the candidate being evaluated, replay stops and the
remaining budget is spent as new work. That can only happen if the checkpoint belongs to a
different question, which the identity rule is designed to prevent.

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
- A run that exhausts its budget writes the checkpoint.
- A run that finishes (`OPTIMAL`, `FEASIBLE`, `INFEASIBLE`) clears it: there is nothing to continue.
- `resume` without a checkpoint behaves like `optimize` with that budget and reports
  `resumed: false`.

`--max-evaluations` keeps one meaning in both commands: the size of the whole search.

## Measured behaviour

Interactions demo fixture, `mode: budgeted`, `ordering: canonical`, `workers: 1`:

| run | evaluations | replayed | executed | status | selected | wall clock |
| --- | --- | --- | --- | --- | --- | --- |
| budget 12 | 14 | 0 | 14 | `BUDGET_EXHAUSTED` | `1, 3, 10` | 2.1 s |
| resume to 24 | 26 | 14 | 12 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` | 0.8 s |
| uninterrupted 24 | 26 | 0 | 26 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` | 2.2 s |

The split run and the uninterrupted run agree on selected set, status and evaluation count. The
resumed invocation cost 0.8 s against 2.2 s for the whole run, because 14 of its 26 evaluations were
answered from the checkpoint.

The 14 against a budget of 12 is a separate, pre-existing defect: `greedy_prefix_search` takes no
budget parameter and walks a whole order, so a run can overshoot. It is recorded as limitation 12 in
[`10-implementation-status.md`](10-implementation-status.md). It does not affect resume
equivalence, because a resumed run walks the same greedy step as the uninterrupted run it is
compared against.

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
- exact mode writes no checkpoint, and a wall-clock stop leaves none either.

## Scope

Adaptive (`mode: budgeted`) search is what this change covers, which is the mode the operator chose
to scope: the optimizer's proposal state, not mid-batch evaluation state.

## Limits

- **Exact mode does not checkpoint, and does not honour the budget.** `exhaustive_search` takes
  neither `progress` nor a budget: it sweeps cardinality levels until it finds a passing candidate
  or proves none exists. A run in `mode: exact` therefore never becomes resumable, and
  `--max-evaluations` has no effect on it. Measured: an exact run on the all-compatible fixture with
  `max_evaluations: 2` stops after 1 evaluation and writes no checkpoint.
- **Mid-batch evaluation state.** Exact mode evaluates a whole cardinality level as one batch. Even
  if it did checkpoint, interrupting inside a batch would repeat that batch. Adaptive mode evaluates
  one candidate at a time, so this does not affect it.
- **A wall-clock stop is not resumable.** `exhausted` is set only when the evaluation budget runs
  out, so a run stopped by `wall_clock_seconds` clears its checkpoint like a finished run. The
  search stopped without knowing how much was left, and resuming it would silently change the
  question from "how far does 30 s get" to "how far does this budget get".
- **Process death mid-run.** The checkpoint is written when a run returns. A run killed by a signal
  or the OOM killer writes nothing, and a later `resume` starts that search over. Periodic mid-run
  writes are not implemented; the operator-facing use case is extending an evaluation budget, which
  returns normally.
- **A hard budget ceiling.** See limitation 12.
- **Beam and local-search variants.** Still open in M2, and they will need to checkpoint through the
  same interface rather than inventing a second one.
