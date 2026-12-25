# Optimization algorithms and correctness

Implement a common optimizer interface with deterministic candidate proposal, evidence ingestion, budget accounting and result extraction.

## Mandatory baselines

- FIFO greedy integration, with declared verification policy.
- Deterministic greedy with alternative fixed orderings (e.g. small diff, low overlap; stable ties).
- Seeded random subset search.
- Independent exhaustive reference for small instances.
- Compare pairwise-only MIS/constraint selection as a useful ablation, not a complete model.

## Exact search

Canonical mode: evaluate descending cardinality with only sound pruning; a passing candidate is optimal only after all larger candidates are conclusively excluded. Permutation mode: explore admissible sequences and safe intermediate-state reuse; enforce a configurable size guard for factorial growth. Use a complete branch-and-bound or equivalent exhaustive enumeration. Unknown outcomes block proof where they could affect it. Never assume that infeasibility of a subset implies infeasibility of supersets. Explicitly document the policy under which each proof holds.

## Constraint model

Use Boolean x_i and maximize Σ x_i in CP-SAT. Support incompatibilities (x_a+x_b ≤ 1), higher-order prohibitions (Σ_{i∈H} x_i ≤ |H|−1), dependencies (x_a ≤ x_b), all-or-nothing equalities, must-include/exclude, duplicate and supersession policies. Preserve provenance, proof scope and classification for each constraint: explicit policy, proven, or heuristic hypothesis. Only the first two may restrict exact search. A CP-SAT optimum over a relaxed known-constraint model is an upper bound, not a verified feasible optimum.

## Adaptive search

1. Try the entire eligible set early; if it passes it is optimal (subject to policy).
2. Obtain a verified incumbent using greedy construction and stable ordering.
3. Rank interactions with static diff/file overlap, cheap symbol overlap and prior evidence. Do not require exhaustive pair testing.
4. Generate large promising candidates from CP-SAT, alternative orders and local PR substitutions; favor cardinality and expected information gain. Evaluate deterministically scheduled batches in parallel.
5. Use Delta Debugging to minimize observed failures, update evidence, and learn hypotheses. Explore repair-by-inclusion as well as removal. Continue until proof or budget exhaustion.
6. Cache evaluations and preserve the best verified candidate. Optional beam/local search variants are heuristics, never proof by themselves.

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

## Non-monotonicity and no-goods

Examples: `{A,B}` fails but `{A,B,C}` passes; `{A}` and `{B}` fail but `{A,B}` passes. A minimized observed failing set is not a universally incompatible group. A conclusive failure under canonical ordering can exclude only the tested assignment by default:

`Σ(i∈S)(1−x_i) + Σ(i∉S)x_i ≥ 1`.

This excludes exactly S, not supersets. Under permutation ordering, a failed sequence rules out only that sequence (or a proved-invalid prefix under the declared policy), not all orders of the subset. A hard monotone exclusion or dependency requires independent justification valid over the scoped search space. Keep heuristic ranking/pruning distinct from proof pruning. Do not treat timeout, flakiness or infrastructure failure as a hard no-good.

Use independent exhaustive results on small synthetic instances to test optimum, bounds and soundness across both policies. Document exponential/factorial worst-case complexity and profile CPU-hour efficiency.
