# Implementation entry point

RCO is implemented through the specification in `docs/`. Read in order:

1. [Mission and formal model](docs/01-formal-model.md)
2. [Architecture and CLI](docs/02-architecture.md)
3. [Snapshot and Git integration](docs/03-git-integration.md)
4. [Verification runtime](docs/04-verification.md)
5. [Optimization algorithms and correctness](docs/05-optimization.md)
6. [Determinism, persistence and reporting](docs/06-runtime-state.md)
7. [Benchmark protocol](docs/07-benchmarks.md)
8. [Milestones and acceptance criteria](docs/08-roadmap.md)
9. [Source provenance and references](docs/09-references.md)
10. [Implementation status and measured results](docs/10-implementation-status.md)

## Non-negotiable invariants

- **Feasibility is not monotone.** A failed subset may have a passing superset. Never prune a
  superset from a failing subset.
- **A failed order does not invalidate other orders of the same subset**, nor its subsets.
- **Infrastructure errors, timeouts and flakiness are not proof of infeasibility.** Only
  conclusive evidence may restrict a proof-producing search.
- **Return a freshly verified local RC and honest bounds**, never an asserted optimum without
  proof.
- **Benchmark oracle data must never reach the blind runtime.**

## Ground rules

- Python 3.12+, Git CLI, SQLite, pytest, uv, Ruff. CP-SAT arrives with milestone 2.
- No LLMs, embeddings or distributed services. No automatic PR modification or upstream merges.
- Verification commands are declared in configuration. Never infer them, and never substitute a
  no-op when configuration is unusable — fail loudly instead.
- Add modules as they become functional; no empty placeholders.

## Working on it

```sh
uv sync --group dev
uv run pytest -q
uv run ruff check .
uv run python examples/demo.py
```

Every behavioural change needs a test over a real Git fixture (`tests/fixtures.py`). Correctness
claims about search require comparison against `optimization.exhaustive_search`, the independent
reference. Record design deviations and measured results in
[docs/10-implementation-status.md](docs/10-implementation-status.md) rather than leaving them in
commit messages.
