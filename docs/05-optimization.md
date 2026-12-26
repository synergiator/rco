# Optimization algorithms and correctness

Implement a common optimizer interface with deterministic candidate proposal, evidence ingestion, budget accounting and result extraction.

## Mandatory baselines

- FIFO greedy integration, with declared verification policy.
- Deterministic greedy with alternative fixed orderings (e.g. small diff, low overlap; stable ties).
- Seeded random subset search.
- Independent exhaustive reference for small instances.
- Compare pairwise-only MIS/constraint selection as a useful ablation, not a complete model.

## Exact search

Canonical mode: evaluate descending cardinality with only sound pruning; a passing candidate is optimal only after all larger candidates in the declared generated search domain are conclusively excluded. Permutation mode: explore admissible sequences and safe intermediate-state reuse; enforce a configurable size guard for factorial growth. Use a complete branch-and-bound or equivalent exhaustive enumeration over the declared generated domain. Unknown outcomes block proof where they could affect it. Never assume that infeasibility of a subset implies infeasibility of supersets. Explicitly document the policy under which each proof holds.

## Constraint model

Use Boolean x_i and maximize Σ x_i in CP-SAT. Support incompatibilities (x_a+x_b ≤ 1), higher-order prohibitions (Σ_{i∈H} x_i ≤ |H|−1), dependencies (x_a ≤ x_b), all-or-nothing equalities, must-include/exclude, duplicate and supersession policies. Preserve provenance, proof scope and classification for each constraint: explicit policy, proven, or heuristic hypothesis. Only the first two may restrict exact search. A CP-SAT optimum over a relaxed known-constraint model is an upper bound, not a verified feasible optimum.

## Adaptive search

1. Try the entire eligible set early; if it passes it is optimal within the declared generated search domain (subject to policy).
2. Obtain a verified incumbent using greedy construction and stable ordering.
3. Rank interactions with static diff/file overlap, cheap symbol overlap and prior evidence. Do not require exhaustive pair testing.
4. Generate large promising candidates from CP-SAT, alternative orders and local PR substitutions; favor cardinality and expected information gain. Evaluate deterministically scheduled batches in parallel.
5. Use Delta Debugging to minimize observed failures, update evidence, and learn hypotheses. Explore repair-by-inclusion as well as removal. Continue until proof or budget exhaustion.
6. Cache evaluations and preserve the best verified candidate. Optional beam/local search variants are heuristics, never proof by themselves.

## Deterministic scheduling, admission, accounting and cleanup

**Bounded batches.** An independent evaluation level is never submitted whole. `evaluate_batches`
(used by the exact sweep through `parallel_prefetch` and by beam expansions) deduplicates order
keys with single-flight semantics, reserves budget for a chunk from the shared `BudgetLedger`
*before* calling the batch evaluator, and truncates a chunk to the slots still available. Chunk
size is bounded by `DEFAULT_BATCH_SIZE = 4` (beam), by `optimization.workers` (exact-mode level
sweeps) or by the beam `batch_size`; results are aligned back to submission order by candidate
identity in `_align_batch_outcomes`, and a substituted or duplicated candidate raises rather than
becoming evidence. A batch already submitted is allowed to finish (bounded in-flight completion);
neither the budget nor a deadline can cancel a call that has started. The adaptive stage loop
still evaluates one candidate at a time because each result can change the next proposal.

**Resource admission rules.** `rco.admission.admit` is a pure controller over declared
`worker_budget` limits (`worker_cap`, `total_cpu`, `total_ram_mb`, `disk_budget_mb`) and
per-worker requests (`cpu_per_worker`, `ram_mb_per_worker`, and a derived per-worker disk share
`disk_budget_mb / worker_cap`). Validation is fail-fast at configuration load (`ConfigError`);
per request slot an impossible request raises `AdmissionError`, and an otherwise valid request
that does not fit the remaining cap or totals is skipped without blocking later fitting requests.
Container resource limits under `resources.*` are independent of host admission budgets. The
batch scheduler enforces admission per worker: `BatchEvaluator` wraps each worker's evaluation
in `AdmissionGate.admitted(worker_id)`, which blocks on a condition variable until
`rco.admission.admit` accepts the request alongside the active ones, and releases the slot on
completion. Concurrency is therefore bounded by both `optimization.workers` (the worker pool)
and the declared `worker_budget` (`worker_cap`, CPU, RAM, disk). `tests/test_admission.py` pins
the pure controller and `tests/test_stats_concurrency.py` pins the gate-to-batch wiring.

**Recorded metrics.** Logical evaluations (`evaluations`/`candidate_evaluations`, including cache
hits and checkpoint replays), physical calls (`physical_evaluations`/`physical_calls`), cache
hits, replayed evaluations, test executions, Git merges and elapsed seconds are recorded
separately; the invariant `logical = physical + cache_hits + replayed` holds and is reported.
Concurrency accounting in the report exposes the configured worker cap (`worker_cap` in
`accounting`, from `worker_budget.worker_cap`), the measured `peak_concurrency`/`peak_workers`
(high-water mark of concurrently admitted physical candidate evaluations), `worker_utilisation`
(peak active workers divided by `worker_cap`), and the CPU/RAM/disk utilisation peaks
(`cpu_utilisation`, `ram_utilisation`, `disk_utilisation`, `peak_cpu`, `peak_ram_mb`,
`peak_disk_mb`), all recorded by `EvaluatorStats.record_concurrency` under a lock so concurrent
workers cannot lose counts. `render_markdown` reports the concurrency row as
`peak <n> of <worker_cap> workers (worker ..%, CPU ..%, RAM ..%, disk ..%)`.

**Cleanup semantics.** Every worktree allocation is scoped. If a batch raises or is cancelled,
`BatchEvaluator.map` cancels pending futures, waits for running ones to stop and runs
`WorktreeAllocator.cleanup` over the scope, removing every recorded worktree idempotently; a
failed or cancelled `run_optimize` also discards the disposable work root and persists progress
atomically. Worker worktree paths are keyed by run, worker, attempt, kind and discriminator, so
concurrent workers never share a checkout.

**Worker-count caveat.** The batch frontier is a function of the configured batch bound. Changing
`optimization.workers` (or `batch_size`) changes chunk boundaries, which can change which
candidates are submitted before a stopping point (a PASS, budget exhaustion or deadline) and
therefore the observed frontier and accounting. Determinism is guaranteed for a fixed schedule
and configuration, including under out-of-order completion
(`tests/test_parallel_scheduler.py`, alongside the admission/accounting tests in
`tests/test_stats_concurrency.py`); never claim cross-worker equivalence without a test that
compares the specific configurations.

## Interaction graph

A deterministic, sparse PR interaction graph (`rco.interaction`) supplies ranking and proposal
hints: shared normalised paths, shared build/dependency files, overlapping diff hunks, duplicate
patch identity and stacked ancestry, with edge kind, weight, source, confidence and provenance.
`low-overlap` orders by actual overlap degree and weight with canonical tie-breaks; `small-diff`
is preserved. Edges are heuristic and never become certified incompatibilities, never prune a
feasible superset and never enter the bound. Missing metadata (no changed files, binary hunks or
unavailable Git facts) is explicit, and fanout/edge caps bound work on large queues. See
[`11-decisions.md`](11-decisions.md) ADR-025.

## Guided ordering

`optimization.ordering: guided` enables the versioned `optimization.guided_order` policy
(version 1; default stays canonical). It emits at most `guided_order.max_candidates` unique
orders: canonical first, reverse only when no declared `depends_on` is violated, then stable
topological orders honouring declared dependencies. Ancestry and interaction evidence only ranks
tie-breaks. Declared cycles raise `ConfigError` naming their members.

## Claim scoping and the generated search domain

Every optimality claim is scoped to the **declared generated search domain**: the exact bounded
set of ordered candidates the declared ordering policy actually enumerates for each admissible
subset. It is not a claim about every permutation unless a coverage count or proof shows that the
generated domain covers the full admissible order space.

The domain is declared by the ordering policy, its bounds, the snapshot's canonical ids and the
declared relations:

- `optimization.ordering: canonical` generates exactly one canonical order per admissible subset.
- `optimization.ordering: permutation` generates unique orders lazily per admissible subset:
  canonical, reverse, then seeded samples, capped at `optimization.max_permutations_per_subset`
  (the legacy `max_permutation_size` field does not enlarge the generated list).
- `optimization.ordering: guided` generates at most `optimization.guided_order.max_candidates`
  unique orders per admissible subset: canonical, admissible reverse, stable topological
  tie-breaks, then seeded swap/insertion neighbourhood moves. It is a bounded neighbourhood
  search, not an exhaustive permutation enumeration.

Declared relations determine subset admissibility and dependency-respecting orders; the seed
and canonical ids make the generated list deterministic. `SearchResult.order_space` reports
coverage for the explored subset: `attempted` generated or evaluated orders, `theoretical`
declared order space (`n!` for permutation ordering, one for canonical, or the guided policy's
generated bound), and `truncated`. For permutation runs, `truncated=True` means the
generated/attempted count is below the factorial count, so no result may claim permutation-space
exhaustion. A full-space exhaustion statement requires an explicit count or proof, for example
every `n!` order generated and conclusively evaluated with `n!` within the policy cap and
`truncated=False`.

An `OPTIMAL` result carries `SearchResult.claim_scope` and `SearchResult.optimality_claim`
recording the domain description and `attempted`/`theoretical` counts. Allowed wording is
"optimal within the declared generated search domain" or "optimal over the order space
generated by this policy". Global-optimality or all-permutations-exhausted wording is forbidden
unless the explicit count or proof covers the full admissible permutation space. A truncated
order space still allows `OPTIMAL` within the declared generated search domain (for example
under `optimization.ordering: permutation` with `max_permutations_per_subset` below `n!`); it
forbids only a permutation-space exhaustion claim. Budget exhaustion, deadlines and inconclusive
outcomes never support an optimality or exhaustion claim: those results are `FEASIBLE`,
`BUDGET_EXHAUSTED` or `UNKNOWN` and carry no `optimality_claim`.

## Non-monotonicity and no-goods

Examples: `{A,B}` fails but `{A,B,C}` passes; `{A}` and `{B}` fail but `{A,B}` passes. A minimized observed failing set is not a universally incompatible group. A conclusive failure under canonical ordering can exclude only the tested assignment by default:

`Σ(i∈S)(1−x_i) + Σ(i∉S)x_i ≥ 1`.

This excludes exactly S, not supersets. Under permutation ordering, a failed sequence rules out only that sequence (or a proved-invalid prefix under the declared policy), not all orders of the subset. A hard monotone exclusion or dependency requires independent justification valid over the scoped search space. Keep heuristic ranking/pruning distinct from proof pruning. Do not treat timeout, flakiness or infrastructure failure as a hard no-good.

Use independent exhaustive results on small synthetic instances to test optimum, bounds and soundness across both policies. Document exponential/factorial worst-case complexity and profile CPU-hour efficiency.
