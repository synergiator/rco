# Milestones and acceptance criteria

## M1 — executable vertical slice

Local ingestion, immutable snapshot, isolated Git integration, configurable isolated verification, greedy and independent exhaustive reference, JSON report, real synthetic Git fixtures. Demonstrate end-to-end optimization on a small repository, including non-monotonic interaction and order-policy differences.

## M2 — adaptive runtime

CP-SAT constraints and provenance, Delta Debugging, local search, deterministic parallel scheduling, SQLite cache, exact/budgeted modes, bounds, checkpoint/resume. Compare against exhaustive reference; test environment-sensitive cache invalidation, unknown outcomes and deterministic repeated runs.

## M3 — scientific evaluation

BulkPR-Bench pinned adapters for both tracks, official scoring integration, representative external cases, baseline comparisons and reproducible measured reports. Run a real external subset; record environment, command lines, and limitations. No invented measurements or weakened tests.

## M4 — real-world GitHub integration

Paginated GitHub ingestion including fork refs, configuration discovery, immutable offline snapshots, local RC export, documentation and reproducible actual public OSS demo (bounded Apache CloudStack or manageable repository).

## Corrective backlog (2026-12-20)

An external review supplied 23 corrective issues against tree `4a3fe869`. Wave 1 is proof soundness,
evidence identity, strict budgets and the overlap heuristic, and it lands before any further search
feature. See [`16-review-pack-backlog.md`](16-review-pack-backlog.md) for what was verified by
execution, the per-milestone adjustments above, and the sequencing.

## Definition of done

- GitHub and local repo input produces a freshly verified RC without AI or upstream mutation.
- Exact small-instance results match independent oracle, including non-monotonic and order-dependent cases.
- Budgeted search returns best verified incumbent and sound bounds/status; unresolved results do not become proof.
- Parallel execution, checkpoint/resume and deterministic replay work under declared assumptions.
- BulkPR oracle-aware reproduces selected reference optima; blind track executes real verification without gold inputs.
- Measured reports compare mandatory baselines; adaptive search shows measurable improvement on at least some benchmark cases, or transparently reports failure to meet this criterion.
- External unsupported cases and limitations are documented; commands reproduce reported tests and benchmarks.

Maintain the architecture/decision records as implementation proceeds. Final engineering summary: implemented features, decisions, test results, actual benchmark measurements, limitations, reproduction commands and next tasks.
