# Milestone 1 implementation status

Measured, not projected. Every command below was run on the host described at the end of this
page.

## What the vertical slice does

| Command | Behaviour |
| --- | --- |
| `rco inspect` | Pins base and PR heads, lists eligibility, reports whether verification is declared. Exit 3 when the configuration is not runnable (for example no gates declared). |
| `rco snapshot` | Not a separate command: `inspect` and `optimize` both persist the immutable snapshot (base SHA, every PR SHA, metadata, Git version) into SQLite, and reports carry its digest. |
| `rco optimize` | Search → verify → fresh re-verification → local ref export → `report.json` + `report.md`. Exit 4 when no fresh PASS exists. |
| `rco verify` | Verifies explicitly named ordered candidates, independently of any search. |
| `rco resume` | Re-runs against the same output directory; the composite cache identity makes completed evaluations reusable. |
| `rco report` | Renders a persisted `report.json` as Markdown, or dumps it as JSON. |

## Implementation decisions worth knowing

**Snapshot population.** Milestone 1 ingests *local* repositories only, with candidate PRs
found at `refs/heads/pr/<id>`. Passing a GitHub URL fails with an explicit message rather than
silently cloning something unverifiable. Paginated GitHub ingestion with fork refs is milestone
4; the provider boundary is isolated in `runner._resolve_repo_path` and `git_ops.snapshot_local`
so the search does not change when it arrives.

**Merge semantics.** Each candidate gets a fresh detached worktree at the pinned base SHA and
is integrated with plain `git merge --no-ff`, with fixed identities and dates so commits are
reproducible. A conflicting step aborts the merge and ends that candidate. Integration stops at
the first conflict because a sequence whose intermediate states do not merge is inadmissible
under both policies.

**`incremental` policy** verifies every prefix in addition to the final state. The prefix
worktrees are created from each intermediate commit, so the policy is enforced on the real
history, not on a re-simulation.

**Outcome classification.** Setup failures are `INFRASTRUCTURE_FAILURE`; build and test
failures are distinct; exit 124 is `TIMEOUT`; differing outcomes across `verification.attempts`
attempts is `FLAKY`. Only `MERGE_CONFLICT`, `BUILD_FAILURE` and `TEST_FAILURE` may inform a
proof.

**Bounds.** The certified upper bound comes from the declared relations: greedy matching in the
incompatibility graph plus must-exclude and broken-dependency propagation. It is sound and
deliberately weak — a CP-SAT model replaces it in milestone 2. `OPTIMAL` is reported only when a
verified incumbent meets the bound (or the exhaustive sweep proved it).

**Determinism.** Candidate generation is seeded; evaluation batches are level-synchronous and
results are consumed in submission order, so worker completion order cannot change a decision.
Parallelism exists only inside `parallel_prefetch`.

**Exact mode** is the independent reference implementation: full enumeration over
`2**K` subsets, cardinality descending, guarded by `optimization.exhaustive_limit`. It is used
in tests as the oracle for the adaptive search, never as the production path for large
instances.

## Measured results

Host: Linux, Python 3.12.3, Git 2.43.0, uv 0.10.2.

Test suite: **116 tests** — unit (`test_models.py`), CLI contract (`test_cli.py`), real-Git
integration (`test_integration.py`), runtime behaviour (`test_runtime.py`), container backend
(`test_container.py`, skipped without an engine) and property tests against the exhaustive
reference (`test_properties.py`).

```
$ uv run pytest -q
116 passed in 25.63s

$ uv run ruff check .
All checks passed!
```

End-to-end demo (`uv run python examples/demo.py`), six PRs covering textual conflict, semantic
conflict, order dependence and a broken PR:

```
policy=final        status=FEASIBLE  selected=4 of 6  bound=6  evaluations=40 (cache 20)  tests=58
policy=incremental  status=FEASIBLE  selected=4 of 6  bound=6  evaluations=40 (cache 20)  tests=58
```

Property tests compare the adaptive search against the exhaustive reference over randomised
non-monotone instances (12 seeds): the adaptive lower bound never exceeds the exhaustive
optimum, and on 4-PR instances with a generous budget it matches it exactly in all 8 seeds.

## Known limitations

1. **No GitHub ingestion yet.** Local repositories only. A remote URL fails with an explicit
   message instead of cloning something it cannot pin reproducibly.
2. **Upper bounds are weak.** Matching-based, not solver-derived; expect a certified gap on
   instances with many independent PRs.
3. **No repair of a failing base**, by design (`docs/01-formal-model.md` lists it as opt-in and
   unimplemented).
4. **Exact mode is exponential** and capped at `exhaustive_limit` (16 by default).
5. **Permutation mode samples orders** (`max_permutations_per_subset`), so canonical exactness
   is not permutation-global exactness.
6. **Container isolation is ordinary Docker.** `--network none`, dropped capabilities and
   resource limits are applied, but this is not a hardened hostile-code boundary.
7. **No benchmark adapters yet.** BulkPR-Bench, MCon4J and AST-Merging are milestone 3.
8. **Wall-clock deadlines can cost reproducibility.** They are reported, not hidden.

## Next milestones

- **M2** — CP-SAT constraint model with provenance, stronger certified bounds, SQLite
  checkpoint/resume of optimizer state, beam and local-search variants, environment-sensitive
  cache invalidation tests.
- **M3** — BulkPR-Bench track A/B adapters, official scoring, MCon4J and AST-Merging cases,
  baseline comparison reports.
- **M4** — Paginated GitHub ingestion with fork refs, configuration discovery, offline
  snapshots and a bounded public-OSS demonstration.
