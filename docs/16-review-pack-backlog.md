# Corrective backlog from the 2026-12-20 external review pack

## What this document is

On 2026-12-20 an external review produced 23 corrective issues (`RCO-01` … `RCO-23`) against this
repository at tree `4a3fe869`, plus an executable regression suite of 166 cases. This document
records what parts of that pack were **verified by execution** rather than accepted as prose, how
the existing milestone plan (`docs/08-roadmap.md`) was adjusted in response, and how the work is
sequenced.

The cross-cutting design demands the pack makes, extracted once instead of per issue, are in
[`17-review-pack-design-principles.md`](17-review-pack-design-principles.md).

The pack itself is not vendored here. Its layout:

| Path | Contents |
| --- | --- |
| `README.md` | how to run the pack, and which claims were *not* validated in its creation environment |
| `COVERAGE.md` | per-issue assertion inventory and outstanding work, plus one separately discovered defect |
| `RCO-00-tracking-issue.md` | priorities, dependency DAG, topological waves, global acceptance gates |
| `rco-review-issues.zip` | the 23 issue definitions |
| `rco-regression-pack.zip` | `tests/review_regression/` (166 cases), `future_contracts/` (the benchmark seam and its 17 contract cases), and `BENCHMARK_CONTRACT.md` |

## What was verified, and how

The pack is a **static review**. Its own README states that the main RCO suite could not be
collected in its creation environment (no network, no `rco` package, no OR-Tools), so it makes no
claim that any case passed or failed against this implementation. Every claim below was therefore
re-checked here before any of it was turned into planned work.

### The pack runs, and splits into red and green

```
uv run pytest -q <pack>/tests/review_regression --ignore=<pack>/tests/review_regression/future_contracts
83 failed, 66 passed
```

149 cases collect outside the contract directory. A first check confirmed the red cases fail for
their **stated invariant** rather than on import: `test_rco_01_exact.py` fails at
`assert result.upper_bound >= 5` with `result.upper_bound == 4` and `status=OPTIMAL`, which is the
defect the issue describes.

The benchmark contracts are counted separately, because their failure mode is different:

```
uv run pytest -q <pack>/tests/review_regression/future_contracts
17 failed
```

All 17 fail on `ModuleNotFoundError: No module named 'rco.benchmarks'`. That is a missing seam, not a
violated invariant, so these cannot establish any benchmark defect — only the shape the seam must
take. Together the pack is 166 cases: 149 existing-interface cases plus 17 contract cases.

Failing cases per issue (only non-zero entries):

| Issue | Failing | Issue | Failing |
| --- | --- | --- | --- |
| RCO-01 | 4 | RCO-11 | 3 |
| RCO-02 | 8 | RCO-12 | 19 |
| RCO-03 | 2 | RCO-13 | 3 |
| RCO-04 | 10 | RCO-14 | 1 |
| RCO-05 | 2 | RCO-15 | 2 |
| RCO-06 | 5 | RCO-16 | 2 |
| RCO-07 | 2 | RCO-17 | 1 |
| RCO-08 | 7 | RCO-18 | 2 |
| RCO-09 | 3 | RCO-19 | 1 |
| RCO-10 | 6 | | |

### Two P0 proof-soundness defects, reproduced directly and since fixed

Both broke the guarantee RCO rests on: that a certified bound contains the true optimum. Both were
reproduced as failing assertions, fixed, and are now covered by green tests (see
[What has landed](#what-has-landed)). The reproductions below are kept because they are the
evidence the fixes answer.

**RCO-01 — `exhaustive_search` certifies OPTIMAL across an unresolved larger order.**
Five PRs, only the size-5 order returns `TIMEOUT`, one size-4 order passes:

```
status: OPTIMAL   lower_bound: 4   upper_bound: 4
```

An order that was never resolved admits a feasible set of size 5, so the true optimum is at least 5
and `upper_bound=4` is below it. The implementation tracks a single `inconclusive` flag and returns
on the first smaller pass.

**RCO-14 (COVERAGE finding) — `independent_set_upper_bound` double-counts a blocked vertex.**
Eligible `{1,2,3}`, exclude `3`, `1` depends on `3`, `1` incompatible with `2`:

```
independent_set_upper_bound = 0
```

Selecting `{2}` is legal, so the true optimum is 1. The function subtracts a blocked dependent (`1`)
and then also subtracts a matching edge containing that same vertex (`1–2`), counting one vertex
twice. The bound is below the true optimum.

### Confirmed by reading the code, not yet reproduced

These were checked against the current source and are consistent with the pack, but were not driven
to a failing execution. They are planned work, not established defects. `RCO-03` and `RCO-04` have
since been reproduced and fixed, and their entries removed from this list (as are `RCO-05`,
`RCO-06`, `RCO-10` and `RCO-12`).

- `verification._base_env` returned `{**os.environ}`, so candidate code ran with the full host
  environment (RCO-08). Reproduced and fixed; see `tests/test_execution_hardening.py` and ADR-024.
- `_baseline_orders`' `low-overlap` sorted by `len(changed_files)`, which measured diff size
  rather than overlap (RCO-19). Reproduced and fixed; see `tests/test_interaction_graph.py` and
  ADR-025.
- `build_report` falls back to `base_evaluation.outcome` for `verification_result`, so a passing
  base with no RC reports `PASS`; `export_ref` names refs `verified/<base8>-<n>prs`, so two
  different candidates of equal size overwrite each other (RCO-11).

## Milestone adjustments

The existing plan listed features and no correctness work. The pack shows the correctness work must
come first, and it changes what "done" means for M2, M3 and M4.

### M2 — correctness before features

Proof soundness and evidence identity lead. `RCO-01`, `RCO-02`, `RCO-03`, `RCO-04` and `RCO-12` land
before any new search variant. M2's previously open items now have named blockers instead of being
open-ended:

| M2 item (was open) | Now |
| --- | --- |
| beam and local-search variants | `RCO-18`, blocked by `RCO-12`, `RCO-14`, `RCO-19` |
| higher-order prohibitions, scalable order generation | `RCO-17`, blocked by `RCO-03`, `RCO-12`, `RCO-19` |
| duplicate/supersession relation kinds | `RCO-19` (interaction graph) then `RCO-17` |
| environment-sensitive cache invalidation tests | `RCO-02` |
| deterministic parallel scheduler | `RCO-15` |
| (not previously listed) hard budget ceiling | `RCO-12` |

The two M2 halves already shipped — CP-SAT bounds and checkpointed resume — remain valid. The pack's
tests for them are red where each still falls short, which is now the acceptance evidence rather than
a gap in the plan.

### M3 — the harness must be independent before any adapter

`RCO-20` (an offline deterministic synthetic harness carrying its own ground truth, never the search
under test) is a mandatory prerequisite; `RCO-21`, `RCO-22` and `RCO-23` are adapters behind it.

The pack's benchmark material is a **contract, not prose**. `BENCHMARK_CONTRACT.md` specifies the
seam and says RCO-20 must establish it:

```
rco.benchmarks.api.run_manifest(manifest: dict, *, output_dir: Path) -> dict
rco.benchmarks.api.score_frozen(witness_path: Path, truth: dict)
```

The 17 cases in `future_contracts/` encode it and are red for a different reason from the rest of the
pack: all 17 fail on `ModuleNotFoundError: No module named 'rco.benchmarks'`, a missing seam rather
than a violated invariant. The binding specifics — now carried in the `design` field of `RCO-20`
through `RCO-23` rather than only in this document — are:

- **Validation precedes execution.** Manifest version, offline mode, fixture checksum, licence,
  pinned revision and declared policy are checked before anything runs, and a failure raises rather
  than falling through to a run.
- **`verification_outcome` and `status` are separate fields.** `UNSUPPORTED` is not `PASS`, and a case
  with no gates is unsupported rather than vacuously green — the same defect class as `RCO-10`.
- **The scorer is the proof mechanism.** `score_frozen` validates a frozen witness against an
  independent passing-order truth table and rejects false optimality, so every `oracle_optimum` must
  satisfy `lower_bound <= oracle_optimum <= upper_bound` and `OPTIMAL` must imply equality.
- **`oracle_gap_percent` is null when `oracle_optimum` is 0**, not a division result.
- **Blind-track leakage is checked by bytes.** No file under the exposed `public_input_path` may
  contain the hidden marker, `optimal_ids` or `hidden_gates`, and the witness is frozen before
  scoring. The byte check is necessary and is not a sandbox proof — process isolation is `RCO-08`.
- **Classify by executing, never by metadata.** A case's expected result is never inferred from its
  `id` or its `derived` flag; `RCO-22` runs the order and classifies the outcome.
- **Immutable identities only.** `RCO-23` rejects a branch name, an absent SHA and a mutable image
  tag, and a replay must leave `refs/heads` byte-identical.
- **Determinism covers logical fields only.** Identical manifests produce identical case rows;
  timing may vary; a warm run reports `cache_hits > 0` while agreeing with the cold run logically.

Definition of done amended: an adapter whose upstream artifact, licence or protocol cannot be
verified reports an explicit blocked status with a reproducible next step. It may not substitute a
local approximation and call the benchmark complete, and it may not report an invented metric.

### M4 — hardening and honest reports before the public demo

The bounded public-OSS demonstration (`RCO-23`) now depends on `RCO-08` and `RCO-11`. Running a public
repository's pull-request code on the host under the current local backend is precisely the hazard
`RCO-08` names, and a base `PASS` must not be reported as an RC verification, which is `RCO-11`.

Not covered by the pack and still open from the original M4 list: configuration discovery, and
offline snapshot export/import as a command.

## Sequencing

The dependency DAG is the pack's, reproduced in the beads workspace (47 blocking edges; the anchor
epic is a parent rather than a prerequisite, so it does not block wave 1). Topological waves, with
the two that have landed marked:

1. `RCO-01` ✅, `RCO-14` ✅ (bound defect only), `RCO-02` ✅, `RCO-03` ✅, `RCO-04` ✅, `RCO-10` ✅, `RCO-12` ✅
2. `RCO-08`, `RCO-13`, `RCO-14`, `RCO-17`, `RCO-20`
3. `RCO-09`, `RCO-18`, `RCO-21`, `RCO-22`
4. `RCO-11`, `RCO-15`
5. `RCO-16`, `RCO-23`

Wave 1 is complete and wave 2 is in progress (`RCO-05`, `RCO-06`, `RCO-07`, `RCO-08` and
`RCO-19` done; `RCO-13`, `RCO-14` part 2, `RCO-17`, `RCO-20` open).

## Working rules for this backlog

Derived from the pack's global acceptance gates and this repository's `AGENTS.md`, and binding on
every issue:

- Reproduce the issue's invariant as a red test **before** the fix, and keep it green afterwards.
  Do not weaken existing assertions, retune fixtures to hide failures, or use broad `xfail`.
- Stage only the target issue's module plus `support.py`, `git_fixture.py`, `conftest.py` and
  `__init__.py`. The pack is deliberately red; adding all modules to mandatory CI before their
  issues are implemented would make CI meaningless.
- Inconclusive outcomes (`TIMEOUT`, `INFRASTRUCTURE_FAILURE`, `FLAKY`, `UNRESOLVED`) never justify a
  certified no-good, and a failed subset never excludes its supersets.
- The pack's oracle in `support.py` enumerates passing orders independently of the production
  optimizer. Use it as truth where it applies; a passing base is not a candidate.
- The Git fixtures use real temporary repositories and fake sentinel credentials. Never run
  untrusted benchmark assets or real code in a credential-bearing environment.
- Each issue closes with its targeted tests, then `uv run ruff check .`, `uv run pytest -q` and
  `uv run python examples/demo.py`, quoting actual output.
- P0 proof, evidence and security changes want an independent review before merge.

## Ordering constraint this backlog imposes on the pack's own tests

The pack cannot be copied wholesale into `tests/` on the strength of its green subset: 83 of the 149
existing-interface cases are red by design, and all 17 contract cases are red until the benchmark
seam exists. Bringing them in means one module at a time, alongside the issue that turns it green.

## What has landed

| Issue | Status | Evidence |
| --- | --- | --- |
| `RCO-01` | fixed | `tests/review_regression/test_rco_01_exact_optimum.py` (23 cases, green) |
| `RCO-14` (bound defect only) | fixed | `tests/test_bound_soundness.py` (63 cases, green) |
| `RCO-02` | fixed | `tests/test_evidence_identity.py` (36 cases, green; ADR-016) |
| `RCO-03` | fixed | `tests/test_prefix_identity.py` (10 cases, green; ADR-017) |
| `RCO-04` | fixed | `tests/test_failure_classification.py` (35 cases, green; ADR-018) |
| `RCO-10` | fixed | `tests/test_gate_semantics.py` (17 cases, green; ADR-019) |
| `RCO-12` | fixed | `tests/test_budget_ledger.py` (50 cases, green; ADR-020; pack's `test_rco_12_budget.py` 20/20 passes) |
| `RCO-05` | fixed | `tests/test_evaluation_pipeline.py` (17 cases, green; ADR-021; pack's `test_rco_05_fresh.py` 4/4 passes) |
| `RCO-06` | fixed | `tests/test_base_attempts.py` (16 cases, green; ADR-022; pack's `test_rco_06_base.py` 6/6 passes) |
| `RCO-07` | fixed | `tests/test_fresh_recovery.py` (13 cases, green; ADR-023; pack's `test_rco_07_fallback.py` 2/2 passes) |
| `RCO-08` | fixed | `tests/test_execution_hardening.py` (19 cases, green; ADR-024; pack's `test_rco_08_security.py` 8/8 passes) |
| `RCO-19` | fixed | `tests/test_interaction_graph.py` (20 cases, green; ADR-025; pack's `test_rco_19_overlap.py` 2/2 passes) |

Each was reproduced as a failing assertion before the fix. `RCO-01` and `RCO-14` produced a
certified bound below the true optimum; `RCO-02` keyed stored verdicts on less than the contract
that produced them; `RCO-03` stored a verdict about one order under another order's key; `RCO-04`
turned non-conflict failures into certified infeasibility. The decisions are ADR-014 (a
cardinality level is closed only by conclusive failures on that level), ADR-015 (the matching
bound is computed over the selectable set, to a fixpoint), ADR-016 (evidence identity is the
whole verification contract), ADR-017 (a prefix failure is evidence about the requested order)
and ADR-018 (a conclusive failure requires positive, candidate-specific evidence) in
[`11-decisions.md`](11-decisions.md). `RCO-10` turned a provisioning step into a verified
candidate; it is ADR-019 (an acceptance gate is required for `PASS`). `RCO-12` let the budget
overshoot and exact mode ignore it; it is ADR-020 (one ledger reserves every evaluation).
`RCO-05` left the fresh gate weaker than the search under `incremental`; it is ADR-021 (one
evaluation pipeline for search and final verification), `RCO-06` made the base a special
case of the same pipeline instead of a single unchecked call (ADR-022), and `RCO-07` made a failed
fresh check fall back through the ranked witness shortlist while quarantining the contradicted
cached PASS (ADR-023).

The implementations are not the pack's files. The pack ships no licence, so its tests are treated as
a specification of behaviour and re-implemented against this repository's models and conventions.
What was adopted directly is its *testing* structure: `tests/independent_oracle.py` (a passing-order
table that never consults the optimizer) and `tests/test_independent_fixtures.py` (self-tests for
the disposable Git fixtures, plus the Git-configuration isolation the pack's `conftest.py` applies).

### Why the independent oracle was needed at all

`tests/test_properties.py` judged `exhaustive_search` against itself, so it could not see a defect
shared by both sides. That is how `RCO-01` survived a suite of 266 tests: the adaptive search was
compared to a reference that reported the same wrong answer. Soundness claims about a bounded
search need truth from outside the search, and `tests/independent_oracle.py` supplies it. Where a
test can brute-force the optimum from the declared relations, as `tests/test_bound_soundness.py`
does, it restates admissibility rather than calling `Relations.admissible`, for the same reason.
