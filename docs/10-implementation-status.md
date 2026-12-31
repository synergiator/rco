# Milestone 1 implementation status

Measured, not projected. Every command below was run on the host described at the end of this
page.

## What the vertical slice does

| Command | Behaviour |
| --- | --- |
| `rco inspect` | Pins base and PR heads, lists eligibility, reports whether verification is declared. Exit 3 when the configuration is not runnable (for example no gates declared). |
| `rco snapshot` | Not a separate command in milestone 1: `inspect` and `optimize` both persist the immutable snapshot (base SHA, every PR SHA, metadata, Git version) into SQLite, and reports carry its digest. |
| `rco optimize` | Search → verify → fresh re-verification → local ref export → `report.json` + `report.md`. Exit 4 when no fresh PASS exists. |
| `rco verify` | Verifies explicitly named ordered candidates, independently of any search. |
| `rco resume` | Re-runs against the same output directory. Snapshot and completed evaluations are reusable; the search proposal sequence restarts, because checkpointed optimizer state is M2. |
| `rco report` | Renders a persisted `report.json` as Markdown, or dumps it as JSON. |

## Implementation decisions worth knowing

**Snapshot population.** Two providers now share one seam
([`12-provider-seam.md`](12-provider-seam.md)): a provider yields a snapshot over an already
materialised local repository, so the search cannot depend on where the commits came from.

- `local` (default) reads candidate PRs from `refs/heads/pr/<id>`.
- `github` materialises a provider-owned bare clone and reads `refs/pull/<n>/head`, which
  GitHub serves anonymously and which includes heads from forks
  ([`14-github-provider.md`](14-github-provider.md)). Without a token the API cannot filter
  merged, closed or draft PRs — those refs survive a merge — and the snapshot reports that
  limitation rather than implying the PRs are all open.

Both produce the same selection for the same commits, which is asserted rather than assumed:
`test_optimize_through_github_provider_matches_the_local_provider` compares the selection, the
status and the snapshot digest across the two providers.

**Merge semantics.** Each candidate gets a fresh detached worktree at the pinned base SHA and
is integrated with plain `git merge --no-ff`, with fixed identities and dates so commits are
reproducible. A conflicting step aborts the merge and ends that candidate. Integration stops at
the first conflict because a sequence whose intermediate states do not merge is inadmissible
under both policies.

**`incremental` policy** verifies every prefix in addition to the final state. The prefix
worktrees are created from each intermediate commit, so the policy is enforced on the real
history, not on a re-simulation. When a prefix fails, `Evaluation.candidate` stays the *requested*
order and the failing prefix is recorded separately as `failed_prefix` with its step, tree and
commit; the evidence is scoped to the request, never to the shorter prefix
([`11-decisions.md`](11-decisions.md) ADR-017).

**Outcome classification.** Only positive, candidate-specific evidence is conclusive. Setup
failures are `INFRASTRUCTURE_FAILURE`; build and test failures are distinct; a timeout is
recorded by the verifier when its own timer fires (`StepResult.timed_out`), so a command that
merely returns 124 is an ordinary failing test. Differing outcomes across
`verification.attempts` attempts is `FLAKY`, and every evaluation records its per-attempt
outcomes (`attempt_outcomes`). Only `MERGE_CONFLICT`, `BUILD_FAILURE` and
`TEST_FAILURE` may inform a proof.

**Base verification** goes through the same `evaluate_candidate` pipeline with the empty order
(ADR-022): a fresh worktree per declared attempt, the same aggregation, and a base must pass every
attempt before search starts. `report["base_verification"]` carries `attempts` and
`attempt_outcomes`; a `FLAKY`, `TIMEOUT` or failing base blocks optimisation and exports nothing.

Git integration is typed: `IntegrationStatus` is `OK`, `CONFLICT` or `ERROR`, and
`MERGE_CONFLICT` is assigned only when `git diff --diff-filter=U` reports unmerged paths with
the probe itself succeeding. A non-zero merge without unmerged entries (missing object,
permission error, disk failure, rejected hook) is `ERROR` -> `INFRASTRUCTURE_FAILURE`, and the
raw exit status and a bounded diagnostic are kept in `IntegrationResult.returncode`/`detail`,
with the per-step status in `IntegrationState.returncode`.
Subprocess signals (negative exit codes) are `INFRASTRUCTURE_FAILURE`. Reserved shell and engine
statuses are classified without free-text matching: 126/127 on both backends, 125 only as a
container-engine error (a local gate may return 125 as its own verdict), and 137/143 as
`UNRESOLVED` because a SIGKILL is not proof of OOM: on the container backend `--rm` removes
the container so the engine's OOM flag cannot be read afterwards, and on the local backend a
host OOM-kill and an external kill look the same.
The fresh re-verification that gates the export is the same `evaluate_candidate` pipeline search
uses (ADR-021): it re-integrates from the pinned base, enforces the same policy in every attempt
(every prefix under `incremental`, the final state only under `final`), and shares the attempt loop
and classification, so a flaky gate is `FLAKY` in both places and a failing prefix blocks the
export even when the final state would pass. It calls the pipeline directly with no store, so a
cached verdict cannot substitute for it. A fresh PASS whose tree differs from the tree search
recorded, or a PASS without a resolvable commit and tree, is `UNRESOLVED` and is not exported. When
it fails, `release_candidate` carries the outcome and the detail beside `verified: false`, so the
reader can tell a failing gate from an infrastructure error.

**Report verification facts.** Report schema version 2 separates `base_verification` (the base
evaluation outcome), `search_verdict` (the historical search evaluation verdict), and
`verification_result` (the current release-candidate verification). When no release candidate
exists, `verification_result` is `NOT_RUN` rather than falling back to the base outcome; the CLI
exits 0 only when a release candidate is freshly verified. Both report JSON and Markdown render the
three facts explicitly.

**Final verification and recovery** (ADR-023): search records every distinct passing witness, and
final verification walks the ranked shortlist (cardinality descending, canonical tie-break) within
`verification.final_verification_budget`, a budget separate from the search budget. A non-PASS
fresh recheck contradicts the search PASS: the cached verdict is quarantined (unreadable and
unwritable in the store, not converted into a proven failure), the next witness is tried, and the
returned result is reconstructed from the candidate that actually reproduced (lower bound, status
downgraded from `OPTIMAL` unless the bound still meets it). If none reproduces, nothing is exported,
the lower bound is 0 and the status is `UNKNOWN`. Reports carry `search.original` and
`final_verification` (attempts, outcomes, contradicted orders, quarantine lifted, fallback,
exhausted, verified, selected).

**Gate semantics.** `PASS` requires at least one acceptance gate (`build` or `test`). `setup`
provisions the environment and is not an acceptance gate: a setup-only configuration is
`UNRESOLVED` at verification time and blocks `rco inspect`, and a command that asserts the
candidate belongs under `build` or `test`. A build-only configuration is a pass labelled
`build-verified` with `tested: false`. Empty and whitespace-only commands are rejected at
configuration validation. Reports carry `coverage` (which categories actually executed, taken
from the recorded steps) and `coverage_level`; `rco inspect --json` has a `gates` block that
agrees with the report's readiness.

**Execution hardening** (ADR-024): local execution assumes trusted PRs. A remote provider
snapshot is refused on the local backend before any gate runs unless
`verification.allow_untrusted_local: true` is set (the container backend is the isolated option);
`rco inspect` reports the same condition as blocking. Candidate processes inherit only an
allowlisted runtime environment (`PATH`, locale and `TZ`) plus declared `verification.env`;
provider tokens, SSH agents, cloud credentials, container sockets and `HOME` are dropped,
secret-named configured values are refused in untrusted mode and redacted from log tails.
Containers run read-only with a `noexec,nosuid,nodev` `/tmp` tmpfs, non-root user, dropped
capabilities, `no-new-privileges`, resource limits, no network by default and only the candidate
worktree mounted. Git plumbing disables hooks, fsmonitor and credential helpers and ignores
user/system Git configuration. Ordinary Docker isolation is not a hostile-code boundary and PRs
can modify the tests the gates run; both limits are documented in `docs/04-verification.md`.

**Evidence identity.** A stored verdict is keyed on the whole verification contract -- snapshot,
ordered candidate, ordering policy, verification policy, backend, gate commands, effective
environment, attempts, timeout, CPU and memory limits, network, image identity and the evidence
schema version -- while the search budget and deadline are excluded, because a resume exists to
raise them. Secret-named environment values enter the identity as a hash. A container backend
without a pinned digest records `reusable: false` and persists nothing, and an unresolvable tag
stops the run instead of producing a verdict of unknown provenance. The resolved digest is fixed
once per verifier and is what executes, so a tag cannot resolve differently between two steps of
one candidate ([`11-decisions.md`](11-decisions.md) ADR-016).

**Bounds.** The certified upper bound comes from the declared relations: greedy matching in the
incompatibility graph plus must-exclude and dependency propagation. It is sound and deliberately
weak — a CP-SAT model replaces it in milestone 2. `OPTIMAL` is reported only when a verified
incumbent meets the bound (or the exhaustive sweep proved it).

Both deductions run over the *selectable* set, not over every id. A PR whose dependency is
excluded or absent cannot be selected either, and the exclusion cascades to its own dependents,
so the selectable set is reduced to a fixpoint before anything is subtracted. Matching pairs are
then formed only inside that set: pairing a selectable PR with an already-unselectable one would
subtract it twice and certify a bound below the true optimum. A PR whose `must_include` member is
absent from the universe makes every subset inadmissible, so the bound is 0.

**Exact mode and unresolved cardinalities.** The exhaustive sweep certifies a size as closed only
when every admissible candidate on that level failed conclusively. An inconclusive outcome
(timeout, infrastructure failure, flaky, unresolved) leaves that level open, so a pass found
below it is `FEASIBLE` with the largest open level as its upper bound. A timeout on the same
level as the pass opens nothing: that size is achieved by the pass and everything above it was
closed separately.

**Interaction graph.** Baseline orderings use a deterministic sparse PR interaction graph
(ADR-025): shared normalised paths, shared build/dependency files, overlapping diff hunks,
duplicate `patch-id` identity and stacked ancestry are typed edges with provenance, unknown
metadata is explicit and fanout/edge caps bound work. `low-overlap` ranks by actual overlap degree
and weight, not by file count. The graph is heuristic: it proposes orders and feeds
`search.interaction_graph`, and never prunes a candidate, enters a proof or changes the bound.

**Determinism.** Candidate generation is seeded; evaluation batches are level-synchronous and
results are consumed in submission order, so worker completion order cannot change a decision.
Parallelism is confined to bounded evaluation batches (beam levels and exact-mode sweeps) at
deterministic barriers: chunks are bounded by `DEFAULT_BATCH_SIZE = 4`,
`optimization.workers` or the beam `batch_size`, truncated to the remaining budget, and aligned
back to submission order by candidate identity (a substituted candidate raises). Duplicate order
keys are single-flighted, budget is reserved before submission, and a batch already submitted is
allowed to finish (bounded in-flight completion). `tests/test_parallel_scheduler.py` pins these
properties with an injected out-of-order completion seam and shows identical results, verdicts
and accounting for a fixed schedule. Resource admission rules are declared by
`worker_budget`/`resources.*` and implemented by the standalone `rco.admission.admit` controller
(request order, per-request `AdmissionError`, skip non-fitting valid requests, container limits
independent of host budgets); `BatchEvaluator` wires it into every worker through
`AdmissionGate.admitted`, so concurrency is bounded by both the worker pool
(`optimization.workers`) and the declared `worker_budget` (`worker_cap`, total/per-worker CPU,
RAM and disk). Recorded accounting separates logical evaluations, physical calls, cache hits and
replays, plus the configured worker cap (`worker_cap`), measured
`peak_concurrency`/`peak_workers`, `worker_utilisation` and CPU/RAM/disk utilisation peaks;
`tests/test_stats_concurrency.py` pins the admission gate and the reported metrics. Failed or
cancelled batches cancel pending futures, wait for running ones and remove every scoped worktree
idempotently; a failed run discards its disposable work root. **Worker-count caveat:** varying
`optimization.workers` changes batch boundaries and can change which candidates are submitted
before a stop, so the batch frontier may differ; cross-worker equivalence must be tested, never
assumed.

**Exact mode** is the independent reference implementation: full enumeration over
`2**K` subsets, cardinality descending, guarded by `optimization.exhaustive_limit`. It is used
in tests as the oracle for the adaptive search, never as the production path for large
instances.

## Measured results

Host: Linux, Python 3.12.3, Git 2.43.0, uv 0.10.2.

Test suite: **587 tests, 1 skipped** — unit (`test_models.py`), CLI contract (`test_cli.py`),
real-Git integration (`test_integration.py`), runtime behaviour (`test_runtime.py`), container
backend (`test_container.py`, skipped without an engine), property tests against the exhaustive
reference (`test_properties.py`), the provider seam (`test_providers.py`), the CP-SAT bound
(`test_solver.py`), GitHub ingestion (`test_github_provider.py`) and the review-pack regression
suites (`test_evidence_identity.py`, `test_prefix_identity.py`, `test_failure_classification.py`,
`test_gate_semantics.py`, `test_budget_ledger.py`, `test_evaluation_pipeline.py`,
`test_base_attempts.py`, `test_fresh_recovery.py`, `test_execution_hardening.py`,
`test_interaction_graph.py`). The single skip
is the live-network test, which is opt-in via `RCO_NETWORK=1`.

```
$ uv run pytest -q
587 passed, 1 skipped in 215.22s (0:03:35)

$ uv run ruff check .
All checks passed!
```

End-to-end demo (`uv run python examples/demo.py`), five runs over two purpose-built
repositories. The upper bound column is the certified one from
[`13-cp-sat-bounds.md`](13-cp-sat-bounds.md); the evaluation counts are unaffected by the
stronger bound.

| run | selected | upper bound | status | evaluations |
| --- | --- | --- | --- | --- |
| interactions, `final` + `canonical` | 4 of 6 | 4 (solver, 14 certified) | `OPTIMAL` | 36 |
| interactions, `final` + `permutation` | 4 of 6 | 6 (0 certified, 88 heuristic) | `FEASIBLE` | 131 |
| interactions, `incremental` + `canonical` | 3 of 6 | 3 (solver, 31 certified) | `OPTIMAL` | 49 |
| interactions, `incremental` + `permutation` | 4 of 6 | 6 (0 certified, 92 heuristic) | `FEASIBLE` | 129 |
| repair, `exact` | 3 of 3 | 3 | `OPTIMAL` | 1 |

The canonical `final` run is now `OPTIMAL`: the certified bound of 4 meets the verified
incumbent of 4. The `incremental + canonical` row is `OPTIMAL` at 3 too, and independently
confirmed by `exhaustive_search` on the same snapshot (3 of 6, 42 evaluations). The counts are
logical reservations; the report also splits them into physical executions, cache hits and
replays. It was `FEASIBLE` with a bound of 6 before the CP-SAT model. The bound was
confirmed independently by `exhaustive_search` over the same snapshot, which finds optimum 4 in
16 evaluations from a separate method.

The permutation rows staying at 6 with zero certified constraints is the provenance rule
working: the explored orders are a sample, so a failure over them cannot certify anything.

Those two rows also exercise the gap classification `docs/06-runtime-state.md` requires.
`search.gaps` separates:

| field | meaning |
| --- | --- |
| `certified` | `upper_bound - lower_bound` where constraints narrowed the bound |
| `estimated` | the same arithmetic over an uninformed bound, explicitly not a proof |
| `external_oracle` | always `null` here; RCO never consults a reference optimum |

A bound of `K` is sound — `docs/06` allows it — but no constraint produced it, so its gap is
labelled an estimate and `report.md` says "remaining room, not a proof" in the row itself. The
informed rows carry only the certified gap.

The soundness guard is tested in both directions. A randomised family test feeds every conclusive
canonical failure in as evidence, so the bound actually tightens rather than staying at `K` and
passing vacuously; an earlier version of that test used no evidence at all and could not have
failed. A companion test routes the *unsound* evidence — the optimum itself, reported as a
conclusive failure — through `classify_failures` under permutation ordering and asserts it is
downgraded to heuristic with the bound left at `K`. A mutation check confirmed the guard is
load-bearing: certifying that same evidence directly breaks 2 of 8 randomised families by pushing
the bound below the optimum.
 This is asserted in
`tests/test_solver.py::test_report_separates_certified_from_estimated_gaps` and its two
companions, one of which caught this distinction being drawn from the bound's *source* instead
of from whether any constraint informed it: a permutation-mode solver bound with zero constraints
was briefly labelled certifying.

The two `incremental` rows are the ordering-policy demonstration: the same six PRs, the same
verification gates, and a one-PR difference caused only by which order the prefix chain takes.

The repair repository is the non-monotonic case: `{5,6}` fails, `{5,6,7}` passes, and the exact
sweep reaches the optimum that no downward-closed search could.

Property tests compare the adaptive search against the exhaustive reference over randomised
non-monotone instances (12 seeds): the adaptive lower bound never exceeds the exhaustive
optimum, and on 4-PR instances with a generous budget it matches it exactly in all 8 seeds.

### Two findings from building the fixtures

**Ordering policy matters through prefix verification, not through Git.** For ordinary content
edits, Git's three-way merge is order-symmetric: merging A-then-B and B-then-A produced
identical trees in every case measured, including rename+edit and a plain rename alongside a
line edit. Modify/delete conflicts are symmetric too (both orders fail). So a plain merge either
works in both orders or in neither.

The ordering policy therefore changes the answer only where the *intermediate* state is
checked — the `incremental` policy — or where a prefix is genuinely unbuildable. Measured on the
six-PR interactions fixture under `incremental`: canonical order reaches **3**, permutation
order reaches **4**, because two PRs consume a symbol renamed by a PR with a higher number, so
only a non-canonical order has a buildable prefix chain. Under `final` both reach 4. This is
why `docs/01-formal-model.md` describes canonical exactness as distinct from
permutation-global exactness.

**That finding exposed a real defect, now fixed.** The whole eligible set used to be probed in
canonical order only, so under `permutation` a set that passes in another order was recorded as
a failure and the search settled for a smaller incumbent. The probe, the seeded random subsets
and repair-by-inclusion now evaluate each subset in its declared orders, and the order list
includes the reverse permutation deterministically (producer-before-consumer is frequently the
reverse of PR-number order). `tests/test_properties.py::test_permutation_reaches_a_subset_canonical_order_cannot`
and `tests/test_integration.py::test_ordering_policy_changes_the_optimum_on_real_git` pin both.

**CI caught a second defect.** The gated demo step and the flaky-gate test together surfaced
that fresh re-verification ran the gates once, ignoring `verification.attempts`. A gate that
alternates pass/fail could therefore be exported as verified even though search had classified
it `FLAKY`. The fresh path now honours the same attempt policy. The test itself was
parity-dependent — it asserted the outcome of an alternating gate whose call count depends on
the search path — so it passed locally and failed on the 3.12 runner; it now pins `workers=1`
and a small budget so the call sequence is fixed.

## Verification evidence

```
$ gh run view 50286253075 --json jobs
test (3.12) -> success
test (3.13) -> success
```

CI runs `ruff check`, the full test suite, the end-to-end demo, and a check that the demo report
contains a freshly verified candidate.

## Known limitations

1. **GitHub ingestion cannot tell open from merged without a token.** `refs/pull/<n>/head`
   survives a merge and a close, so a token-free snapshot includes every advertised head. The
   snapshot says so in its notes and `rco inspect` surfaces it; it never claims those PRs are
   open. With `GITHUB_TOKEN` set, the REST API filters merged, closed and draft PRs and supplies
   titles. The API path is bounded at 100 pages (10,000 PRs) and reports reaching the bound.
2. **Upper bounds are exact only over the declared relations and proven evidence.** The CP-SAT
   bound closes the gap when declared relations or conclusive canonical failures constrain the
   problem. With neither, it stays at K, as the permutation demo rows show: 6 certified against
   4 verified. Higher-order prohibitions, duplicate and supersession policies are not modelled
   (`13-cp-sat-bounds.md`).
3. **No repair of a failing base**, by design (`docs/01-formal-model.md` lists it as opt-in and
   unimplemented).
4. **Exact mode is exponential** and capped at `exhaustive_limit` (16 by default).
5. **Permutation mode samples orders** (`max_permutations_per_subset`), so canonical exactness
   is not permutation-global exactness.
6. **Container isolation is ordinary Docker.** `--network none`, dropped capabilities and
   resource limits are applied, but this is not a hardened hostile-code boundary.
7. **Only the opt-in `bulkpr` adapter exists** (local fixture, upstream blocked); MCon4J and AST-Merging are M3.
8. **Wall-clock deadlines can cost reproducibility.** They are reported, not hidden.
9. **Parallelism is limited to independent evaluation batches.** Beam levels and exact-mode
   sweeps submit capped batches of independent proposals, but the adaptive stage loop still
   evaluates one candidate at a time because each result can change the next proposal. The demo's
   permutation runs are the slowest for this reason. Because chunk size follows
   `optimization.workers`, varying worker counts can change the batch frontier; determinism is
   claimed only for a fixed schedule/configuration (`tests/test_parallel_scheduler.py`).
10. **`resume` continues a search; it does not restart one.** A budget-exhausted adaptive run
    persists its search progress (evaluations spent, phase, bounds, and the observation list) and
    `resume` replays the recorded observations instead of paying for them again. Progress is
    identified by the snapshot and a *resume digest* that excludes the evaluation budget and the
    wall-clock deadline — those bound how far a search goes, so a resume exists to change them.
    See [`15-checkpointed-resume.md`](15-checkpointed-resume.md).
11. **`snapshot` is not a separate command.** `inspect` and `optimize` both persist the immutable
    snapshot; `docs/02-architecture.md` lists `rco snapshot` as the target interface.
12. **The evaluation budget is a hard ceiling on logical evaluations.** One ledger reserves a
    logical evaluation for every attempted ordered candidate before submitting — cache hits and
    checkpoint replays included — across greedy, delta-debug, solver proposals, random subsets,
    repair-by-inclusion and the exact sweep. `--max-evaluations 12` spends 12, not 14. A batch
    already submitted is allowed to finish (bounded in-flight completion); a deadline stops new
    submissions. Exact mode honours the budget and returns a partial bound rather than OPTIMAL,
    but it takes no progress object, so a budget-exhausted exact run is not resumable.

## Next milestones

- **M2 (in progress)** — CP-SAT constraint model with provenance and stronger certified bounds:
  **done** ([`13-cp-sat-bounds.md`](13-cp-sat-bounds.md)). Checkpointed `resume` of optimizer
  state: **done** ([`15-checkpointed-resume.md`](15-checkpointed-resume.md)). Budget ledger:
  **done** (ADR-020; exact mode honours its budget, all paths reserve through one ledger).
  Still open: beam and local-search variants, higher-order prohibitions and
  duplicate/supersession relations, environment-sensitive cache invalidation tests, and exact
  mode resumability.
- **M3** — BulkPR-Bench track A/B adapters, official scoring, MCon4J and AST-Merging cases,
  baseline comparison reports.
- **M4 (in progress)** — Paginated GitHub ingestion with fork refs: **done**
  ([`14-github-provider.md`](14-github-provider.md)). Still open: configuration discovery,
  explicit offline snapshot export/import as a command, and a bounded public-OSS demonstration.

## Optimization experiments — run profiling

Every optimize/resume invocation records `accounting.profile` through report construction.
`process_cpu_seconds` counts host process CPU including native libraries, excluding subprocesses.
`inclusive` holds monotonic wall seconds and calls per event, including Git, verification gates,
solver model/solve, evaluation cache, checkpoints, snapshot, base, search and fresh checks.
Nested and concurrent calls overlap. Do not sum them or subtract them to estimate Python time.
Measurements are diagnostic only. They never influence selection, evidence identity or proofs.

A single cold exact run on `build_textual_conflict` with one worker and the declared shell gate
`test -f src/pkg/shared.py` selected 1 and 3. On Linux, Python 3.12.16 and Git 2.56.1, the
0.724 s run recorded 112 Git calls (0.393 s inclusive), four gate calls including base
(0.311 s inclusive), and 0.092 s process CPU. This is a tiny plumbing fixture, not a forecast
for CI workloads. Reproduce the parallel accounting check with
`uv run pytest -q tests/test_profiling.py`.

### Ordered prefix sweep

`optimization: {mode: exact, prefix_pruning: true}` opts into a streaming descending-size
sweep. It calls the same bounded order generator as the independent exhaustive reference.
An in-memory trie cuts identical ordered starts after a confirmed Git conflict, or strict
extensions of the same failed intermediate gate under incremental verification. It requires
positive evidence in this run and a pinned backend. Cached, inconclusive, final-only gate and
inconsistent retry evidence cannot create a cut. No unordered superset is excluded. The bounded
batch can finish before learning a cut. The search stops after the first passing batch and may
therefore have fewer fallback witnesses. Generation remains exponential/factorial in the worst
case. The trie saves executions, not generation of the seeded permutation stream.

Inspect `search.proofs` for the order, failing prefix, scope, attempt count and skipped orders,
and `accounting.orders_pruned` for their total. Skipped orders do not spend evaluation slots.
`uv run pytest -q tests/test_prefix_search.py` passed 9 tests locally. Both two-attempt real Git
cases used fewer physical evaluations with the same selection and bound as the reference.

### Speculative Git object integration

`optimization.object_integration: true` previews final-policy search candidates with
`merge-tree --write-tree` and `commit-tree` (normal no-ff message, identity and parents).
Already integrated heads are no-ops. It materializes the final checkout for gates and keeps
a separate evidence identity. Unsupported plumbing and conflict predictions fall back to
canonical worktree integration. Interruptions are inconclusive. A conclusive gate failure
on a preview requires an additional cold merge and gate check, with disagreement unresolved.
Use deterministic gates without external side effects. Prefix reuse is bypassed for these
previews. Incremental runs, base checks and final exports still use ordinary worktrees.
Export requires matching commit and tree. The preview creates ordinary unreferenced Git
objects that Git can collect. It may lose on conflict-heavy or gate-heavy workloads.

`uv run pytest -q tests/test_object_integration.py` passed 6 tests locally, including repeat
heads, conflicting edits, unsupported Git, and a deliberately mismatched history. On the
three-PR shell-gate profiling case, 98 Git calls (two previews completed, two fell back)
took 0.747 s end to end versus 112 calls in 0.724 s for the baseline. Single samples do
not establish a speedup.

### Adaptive neighborhoods and Bayesian ranking

Enable in budgeted mode with `optimization.adaptive: {rounds: 12, width: 24, bayesian: true,
exploration: 1.0}`. Default rounds are zero. Positive rounds use the early delta-debugging slot,
after the full-set probe and before existing greedy and solver phases. All stages draw from the
same logical budget. Each round proposes up to `width` unseen orders via grow, exchange, graph
cluster and random restart operators. Repair closes groups, transitive dependencies and mandatory
IDs, then the ordinary relation and ordering rules decide admissibility. Successful gains
increase an operator's sampling weight. A finite draw cap may end the phase early.

For each query the Beta(1,1) model weights distinct conclusive observations by fourth-power
Jaccard similarity of membership and relative-position features. The score combines expected
cardinality gain and posterior standard deviation divided by a static work proxy (changed lines
and prefix count). It uses neither worker timings nor externally supplied labels. The posterior
is a heuristic, not a calibrated probability. Setting `bayesian: false` ranks by size. Neither
operator rewards nor predictions enter the proof model. Resume reconstructs both from committed
observations. See `search.adaptive` in the JSON report.

`uv run pytest -q tests/test_adaptive_neighborhood.py` passed 27 tests, including 24 seeded
comparisons to exhaustive optima and a split-versus-continuous real Git run. For that resume
test the optional solver is disabled so early certification cannot close the checkpoint.

### Optional Rust acceleration

The candidate scorer has a separate PyO3 implementation. See
[native/ranking](../native/ranking/README.md) for a locked release build and benchmark.
Python remains the default. The native backend only computes posterior means and
uncertainties, and receives no PR code. The solver, evidence, selection and verification
paths remain shared.

`examples/ranking_benchmark.py` compares identical seeded random feature masks and includes
packing and transfer time. Local CPython 3.12.16 and rustc 1.101.0, median of seven repeats,
with other test activity on the same host:

| PR-sized masks | queries × observations | Python ms | Rust ms | ratio |
| --- | --- | ---: | ---: | ---: |
| 20 | 8 × 8 | 0.0286 | 0.0093 | 3.09× |
| 100 | 24 × 128 | 1.440 | 0.0996 | 14.46× |
| 500 | 64 × 512 | 16.960 | 3.343 | 5.07× |

These are synthetic kernel measurements. They do not predict end-to-end speedup. The
three-PR Git example used only 0.067 ms of Python posterior calculation in five rounds.
The parity suite checks exact float equality on the host as well as a real Git release.

### Experimental local QUBO samplers

Set `optimization.adaptive: {rounds: 8, sampler: qaoa}` for a CPU state-vector experiment
or select `anneal` for classical simulated annealing. The default is `"off"`. No account,
QPU or external service is involved. Both are candidate generators only.

`rco.search.qubo.build_qubo` minimizes negative cardinality plus a penalty of n+1 per
violated binary condition for declared must-include, must-exclude, incompatible, dependency
and equal-group constraints. The returned upper-triangular coefficients use integer indices
and include diagonal linear terms and a separate offset. A sampler callable receives a
conditional QUBO, seeded RNG and requested read count. It yields integer masks, least
significant bit first. For more than ten PRs each round selects ten free bits and freezes
the others to the incumbent. This restricts only that round's suggestions. The p=1
simulator chooses angles by mean energy over a fixed grid and samples the resulting
distribution. It explicitly enumerates up to 1024 amplitudes. There is no speedup claim.

The regular optimizer rechecks admissibility, ordering and actual gates. Sampled energies
cannot certify feasibility or exclude another order. `uv run pytest -q tests/test_qubo.py`
passed 6 tests locally, covering all 128 assignments of a seven-variable policy, conditional
offsets, circuit probabilities, both seeded samplers and real Git verification against
the exhaustive reference.

### Shared-hunk ranking and paired comparison

`optimization.adaptive.overlap_cost` is a nonnegative surcharge on the work proxy for
Bayesian-ranked candidates that include at least one pair with shared diff hunks. Its default
of 1 doubles the proxy once. Zero disables it. The shared-hunk signal never forbids a
candidate. The option only affects enabled adaptive rounds.

Run `uv run python -m examples.compare_search` from the repository root. Each row uses a
new temporary Git repo, one worker, the canonical order policy and a fresh output directory.
Four-PR clean runs check a file and four-PR broken runs reject alpha at every prefix.
The six-PR test uses the demo files with a short explicit page-budget and import gate,
not the full pytest suite. Local CPython 3.12.16 and Git 2.56.1, one observation per row
while other tests ran:

| Fixture and strategy | Verified size | Upper bound | Logical / physical | Git calls | Seconds |
| --- | ---: | ---: | ---: | ---: | ---: |
| Clean reference | 4 | 4 | 1 / 1 | 86 | 0.562 |
| Clean object preview | 4 | 4 | 1 / 1 | 65 | 0.429 |
| Broken reference | 3 | 3 | 5 / 5 | 196 | 1.407 |
| Broken prefix cuts | 3 | 3 | 2 / 2 | 127 | 1.036 |
| Six PRs, exhaustive | 4 | 4 | 22 / 22 | 534 | 3.405 |
| Six PRs, existing budgeted | 3 | 5 | 12 / 9 | 240 | 2.238 |
| Six PRs, adaptive size ranking | 3 | 4 | 12 / 12 | 350 | 2.276 |
| Six PRs, Bayesian without surcharge | 3 | 4 | 12 / 12 | 330 | 2.092 |
| Six PRs, Bayesian with surcharge | 4 | 5 | 12 / 11 | 330 | 2.726 |
| Six PRs, with annealing proposals | 4 | 5 | 12 / 12 | 367 | 2.791 |
| Six PRs, with simulated QAOA proposals | 4 | 5 | 12 / 12 | 356 | 2.957 |

The surcharge was developed after inspecting the trace on this fixture. It improved yield
here while consuming more wall time than the baseline. The budgeted runs that matched
the reference optimum did not certify it on their own. Neither sampler improved on
classical ranking here. These are development results, not an independent evaluation.

### CI review

The ordinary Python matrix remains in place. A separate read-only CI job builds the locked
Rust extension, checks Rust formatting, tests and Clippy, requires a successful import, then
runs native parity tests and uploads raw comparison data. Timings are observations, never
pass/fail thresholds. The original end-to-end demo produced five verified local exports on
this host. The full Python-only stack through the adaptive branch ran 849 tests successfully
with four skips on Python 3.12.16 (three live Docker cases and one network case).

### Real oss-replay comparison (RCO SOTA check)

A real public queue was replayed end to end through `oss-replay` with the performance-stack
stages enabled: `apache/cloudstack-terraform-provider` base
`7d68f8118b9099d680cbdaebad55c233cee5071a`, 24 pinned PR heads, container backend with a
pinned local arm64 image digest, budget 24, five algorithms (`fifo`, `greedy-small`, `random`,
`adaptive`, `exact`), `prefix_pruning`, `object_integration` and adaptive Bayesian ranking with
annealing proposals and overlap cost. Measured, one run, 1078.9 s total wall:
fifo and greedy-small each accepted 20 PRs (same tree `bd2ae523…`), adaptive reached 15
(BUDGET_EXHAUSTED), random 3, and exact with prefix pruning pruned 253 ordered starts and
tightened the certified upper bound from 24 to 22 without reaching a passing size inside the
budget. `fifo`/`adaptive` rows show real object-preview accounting (23/21 candidates, 228/178
steps); `exact` made 488 Git merges. No independent oracle exists, so oracle fields are null and
only certified bounds are reported. Manifest, reproduction steps, per-row object/prefix accounting
and limits are in
[`19-oss-replay-cstp-comparison.md`](19-oss-replay-cstp-comparison.md) and
`benchmarks/cstp_oss_replay_manifest.json`. The replay's `report.csv`/`report.md` now include the
search-stage accounting columns (`git_merges`, `test_executions`, `object_candidates`,
`object_steps`, `object_fallbacks`, `object_rechecks`, `prefix_reuses`, `prefix_steps_reused`,
`orders_pruned`) and each adaptive row records its `adaptive` stats. Passing a registry port in
`image` now survives digest normalization (`127.0.0.1:5000/name@sha256:…`), which the local
image required.

## GitLab provider

Added strict, API-backed GitLab MR ingestion without changing the optimization domain or
snapshot schema, plus the advisory CI component, exact-commit bundle handoff, read-only merge
train advisor, offline train replay and explicit dependency/closing-issue advice. See
[GitLab provider](18-gitlab-provider.md). Verified with real local bare Git remotes and injected
API payloads; live GitLab access and a live GitLab CI lint/runner run were not available in this
environment.
