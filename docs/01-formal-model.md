# Mission and formal model

RCO Discovery selects unchanged PRs, maximizing safe delivery rather than FIFO throughput. Given immutable base commit B, eligible PR set P of size K (each PR pinned to a head SHA), subset R ⊆ P, permutation O of R, deterministic Git integration M and configured verification V, maximize |R| subject to M(B,O) succeeding and V(M(B,O)) = PASS. Count PR identities, not commits, lines or files. Handle duplicate/superseding changes according to declared constraints; do not inflate yield by counting the same changes twice without documenting policy.

## Policies

- Verification `final` (default): only final state needs to pass build and full configured tests; intermediate states must merge, but may fail verification. `incremental`: every intermediate integration state must pass gates.
- Ordering `canonical`: one fixed, reproducible order, documented and recorded. `permutation`: search other orders; use stable tie-breaking. Canonical exactness is not permutation-global exactness.
- Default base must pass; explicitly opt in to search for repairs of a failing base.
- Explicit eligibility and selection policies are part of the mathematical problem.

The verification engine is a costly black-box oracle. Passing the chosen tests establishes feasibility under that policy, not complete semantic correctness or release readiness. A subset can fail while a superset passes, and separately failing PRs can succeed together. This invalidates ordinary downward-closed feasibility assumptions. Textual conflicts, semantic conflicts, higher-order interactions, dependencies, all-or-nothing groups, duplicates and supersession must be distinguishable.

## Scope

Deterministic, local, language-agnostic, parallel, resource-aware, research-grade. No automatic PR modification or upstream merges. RCO Repair (AI-assisted resolution) is a possible subsequent project, not part of this MVP. Other non-goals: LLMs/embeddings, language-specific deep static analyzers, approval automation, SaaS, dashboard, Kubernetes, multi-host coordination.
