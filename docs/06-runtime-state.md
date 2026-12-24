# Determinism, state and reporting

## Scheduling and budgets

Given pinned snapshot/config/environment, seed, evaluation budget and deterministic verification outcomes, return identical selected IDs and equivalent RC content. Use stable ordering and tie-breaking, deterministic solver settings and ordered evaluation batches; never let worker completion order alter search decisions. Count candidate evaluations and actual test executions separately; support CPU/memory per worker, global budgets, optional wall-clock deadline, checkpoint/resume. Define precise counting and retry rules. Wall-clock termination and flaky external dependencies can impair reproducibility; report this.

## SQLite persistence

Persist snapshots, PR metadata, ordered candidates, intermediate integration states, merge/build/test results, conflicts, constraint evidence, optimizer checkpoints, incumbent and resource accounting. Cache identity includes base SHA, PR SHAs, order, merge/verification policy, relevant Git settings/version, verification command/config digest and environment identity (image digest, dependencies/external suite as applicable). Cache merge and verification separately when useful. Never reuse stale or differently scoped evidence. Make writes transactional; resume from durable checkpoints without repeating finished evaluations unnecessarily. Keep unknown/retryable outcomes distinct from definitive results.

## Output contract

Emit complete JSON and human-readable Markdown. Fields at minimum:

- repository, base_sha, total_open_prs, eligible_prs, snapshot/config/environment identity and both policies;
- selected_count, selected_prs, excluded_prs (with evidence/reasons for each), merge_order, release_candidate_sha/tree_sha, base verification, historical search verdict, and current release-candidate verification;
- optimization_status, lower_bound, upper_bound, optimality_gap_percent, candidate_evaluations, cache_hits, test executions, resource use.

Statuses: `OPTIMAL`, `FEASIBLE`, `BUDGET_EXHAUSTED`, `INFEASIBLE`, `UNKNOWN`. Report verification separately from search status. OPTIMAL needs a sound proof within the declared policy; INFEASIBLE requires proof that no admissible candidate exists. If no verified incumbent exists, do not claim a feasible lower-bound witness. With verified incumbent size L, use certified upper bound U from sound constraints/proof or K; report certified absolute gap U−L and define relative bound (U−L)/U when U>0, explicitly handle zero. Distinguish estimated gaps from certified bounds and external oracle gaps. A budget-expired run may still contain a verified feasible candidate. Do not export an unverified candidate as PASS. All selected/excluded arrays and counts must agree. Distinguish proven incompatibility, explicit exclusion, solution-dependent exclusion, unknown and budget exhaustion. Export local ref/bundle and replay metadata.
