# Implementation entry point

Implement RCO according to the linked specifications; this scaffold contains no optimizer yet. Deliver a working vertical slice before adaptive search. Use Python 3.12+, Git CLI, CP-SAT, SQLite, isolated container execution, pytest, uv and Ruff. Do not introduce AI or distributed services.

Read in order:

1. [Mission and formal model](docs/01-formal-model.md)
2. [Architecture and CLI](docs/02-architecture.md)
3. [Snapshot and Git integration](docs/03-git-integration.md)
4. [Verification runtime](docs/04-verification.md)
5. [Optimization algorithms and correctness](docs/05-optimization.md)
6. [Determinism, persistence and reporting](docs/06-runtime-state.md)
7. [Benchmark protocol](docs/07-benchmarks.md)
8. [Milestones and acceptance criteria](docs/08-roadmap.md)
9. [Source provenance and references](docs/09-references.md)

Critical invariants: a failed subset may have a passing superset; a failed order does not necessarily invalidate its subset; infrastructure errors are not proof of infeasibility. Only sound constraints can narrow a proof-producing search. Return a freshly verified local RC and honest bounds, not an asserted optimum without proof. Benchmark oracle data must never reach the blind runtime.

Start at milestone 1. Add actual modules as they become functional rather than creating empty placeholders. Record design deviations and empirical results. Use the independent exhaustive reference to validate solver correctness.
