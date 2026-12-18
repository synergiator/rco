# RCO — Release Candidate Optimizer

Deterministic, language-agnostic discovery of the largest verified subset of concurrent pull requests, under a declared merge and verification policy. Intended repository: `synergiator/rco`.

This is an **initial scaffold**, not a working optimizer. The technical specification is in `docs/`. Start with [AGENTS.md](AGENTS.md).

## Bootstrap

Prerequisites: Linux, Python 3.12+, Git (prefer >= 2.38), uv, and a Docker-compatible isolated execution backend for future verification.

```sh
uv sync --group dev
uv run rco --help
uv run rco --version
uv run pytest
uv run ruff check .
```

The bootstrap CLI currently exposes help and version only. The following is the **target interface**, to be implemented:

```sh
rco optimize --repo https://github.com/OWNER/REPO --base main \
  --config examples/rco.yaml --mode budgeted --workers 16 --max-evaluations 1000
```

See [the roadmap](docs/08-roadmap.md) for milestones and [benchmark protocol](docs/07-benchmarks.md) for the evaluation plan. The sample configuration is illustrative, not an automatic verification recipe for arbitrary repositories.

## Initial setup decisions

The dependency lock is intentionally not fabricated: run `uv lock` with registry access, then commit `uv.lock`. Runtime dependencies are added when implemented. An OSS license has not yet been selected; choose one before public distribution. The Dockerfile packages the CLI, not an isolated verification worker.
