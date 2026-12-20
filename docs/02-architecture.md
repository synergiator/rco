# Architecture and CLI

## Data flow

`provider → immutable snapshot → lightweight static analysis → optimizer → scheduler → isolated Git merge → verification → evidence/cache → optimizer → best verified RC + report`

The optimizer proposes ordered subsets; the integration and verification engines return structured evidence; the scheduler commits results in stable order. Keep solver and runtime independently testable. Dependencies: Python 3.12+, Git CLI, OR-Tools CP-SAT, SQLite, Docker-compatible backend, Pydantic, Typer or argparse, pytest, uv and Ruff. Avoid unnecessary dependencies; consider Rust only after profiling.

## Target CLI

| Command | Responsibility |
| --- | --- |
| `rco inspect` | Inspect repository, eligibility and verification configuration; suggest missing configuration. |
| `rco snapshot` | Pin base/head refs and export reusable manifest. |
| `rco optimize` | Run exact or budgeted optimization over a snapshot. |
| `rco verify` | Verify a specified candidate with declared policy. |
| `rco resume` | Continue a budget-exhausted run from its checkpoint instead of restarting it. |
| `rco benchmark` | Execute selected benchmark track, algorithms and budgets. |
| `rco report` | Render persisted runs and benchmark results. |

Support GitHub URL and local repositories with explicit branch/commit references, offline replay, `--repo`, `--base`, `--config`, `--mode`, `--workers`, `--max-evaluations`; expose ordering, verification policy, seed, resource limits and checkpoint controls. See `examples/rco.yaml`. Repository-only invocation may discover config; if discovery is unreliable, generate a suggestion and stop without verification. Never substitute no-op commands.

## Intended module layout (create incrementally)

```text
src/rco/
  cli.py, config.py, models.py
  providers/{github,local}.py
  git/{snapshot,merge,worktree}.py
  verification/{runner,container}.py
  optimization/{baseline,exhaustive,constraints,delta_debugging,adaptive}.py
  scheduler/  storage/  benchmarks/  reporting/
tests/{unit,integration,property,fixtures}/
benchmarks/{bulkpr,mcon4j,ast_merging}/
```

Use typed, serializable contracts for snapshots, PRs, candidate ordered sequences, outcomes, constraint evidence, budgets and reports. The scaffold's CLI is deliberately minimal; implement commands in milestone order. Keep dependency direction toward domain models, not CLI internals.
