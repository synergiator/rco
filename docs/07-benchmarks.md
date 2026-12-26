# Research-grade benchmark protocol

Benchmark adapters and actual measured results are MVP deliverables. Pin upstream revisions/artifacts, document dependencies, licenses, unsupported cases and reproducible commands. Do not bundle large external datasets in the repository. See [references](09-references.md).

## P0: BulkPR-Bench

Primary source: https://github.com/Eureka246/BulkPR-Bench-Release ; paper https://arxiv.org/abs/2608.02685 ; archived artifact https://doi.org/10.5281/zenodo.21717779 . The shared specification describes 18 pools, 581 PRs, 222 relation atoms and 1,232 generated tasks; verify against the pinned release. Prefer official task generation, verification, oracle and scoring tools. Implement smoke and full modes.

**Track A — oracle-aware:** supply declared relations to the constraint solver; reproduce selected reference optima and valid witnesses. Validate solver correctness separately from discovery.

**Track B — blind runtime:** supply only pinned base, candidate PR refs/diffs, public verification commands and allowed metadata. No gold relations, oracle selections, hidden verifier files or labels may reach optimizer inputs. Run normal RCO; score afterward using independently isolated official scorer. Report public-test yield, hidden safety-gated yield, and official RDS/Global-SGY when protocol permits. Honor official rolling/incremental verification and order requirements where applicable; do not equate final-only RCO runs with the official protocol. Public pools are development data, not a genuinely unseen evaluation set.

## P1: Secondary executable datasets

Adapters `mcon4j` and `ast-merging` consume the `normalized-test-v1` schema, materialize base
files and `candidate_order` into a temporary real Git repository, merge each candidate and
run declared gates. Classification comes only from execution: conflicting merge ->
`MERGE_CONFLICT`, clean merge with failing gates -> `TEST_FAILURE`, clean merge with passing
gates -> `PASS`, no gates -> `UNSUPPORTED` (never `PASS`). Reports carry `provenance.sha256`,
`provenance.license` and `provenance.source`; missing provenance or malformed JSON is a
validation failure. Offline fixtures are derived synthetic cases marked `derived: true` (not
original upstream rows). Required toolchains: Git CLI and Python 3.12.

- MCon4J: https://arxiv.org/abs/2003.00154 . Reports 389 three-way and 389 octopus scenarios.
  Artifact is opt-in and currently blocked: no pinned executable artifact was located and its
  licence is unverified; octopus scenarios remain unsupported.
- AST-Merging-Evaluation: https://github.com/benedikt-schesch/AST-Merging-Evaluation . Upstream
  repository is opt-in and not fetched or pinned here; large assets are never committed to
  git, its licence is unverified and unbundled language toolchain scenarios are unsupported.

## P0: Synthetic Git fixtures with exact optima

Generate real tiny repositories, known constraints/behavior and independent exhaustive witnesses. Include all compatible; one PR blocks many; pairwise textual and semantic conflicts; three-way semantic conflict; dependencies and cycles; duplicates; non-monotonic repair by addition; individually failing PRs that succeed together; order-dependent feasibility; final pass with intermediate failure; flaky tests; infrastructure failure; failing base; multiple equally optimal subsets. Add timeout, stale cache and resume cases as runtime regressions. Property tests compare optimized solutions and bounds to independent exhaustive search. Exercise canonical/permutation and final/incremental combinations.

## P2: Real public OSS demonstration

Pinned bounded snapshot of a manageable repository or Apache CloudStack; historical queue replay where possible. Record provenance and verification environment, do not alter upstream. Distinguish historical replay from real contemporaneous PR queue.

## Metrics and comparison

Compare FIFO, alternative greedy, seeded random, exhaustive (small cases), pairwise-model ablation and adaptive optimizer using identical snapshots, policies, environment and budgets. Capture K, R, R/K, oracle optimum, absolute and relative oracle gap `(optimum−R)/optimum` (explicit zero handling), candidate evaluations, builds/tests, Git merges, time to first/best verified RC, elapsed time, CPU hours, peak memory, cache hits, worker utilization, hidden verifier success and repeated-run reproducibility. Investigate rather than hide cases exceeding modeled oracle. Publish JSON/CSV/Markdown plus anytime curves (best verified cardinality vs evaluations, CPU hours or elapsed time). Separate certified bounds from measured oracle gaps. Report actual measured results only, including failures and unsupported cases. Assess yield per CPU-hour, not just maximum yield.
