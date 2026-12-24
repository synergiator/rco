# Benchmark workspace

See [protocol](../docs/07-benchmarks.md). Fixtures live in `rco.benchmarks.fixtures`; `benchmarks/fixture_catalogue.json` pins checksums, licence (`MIT`) and revision (`rco-synthetic-fixtures-v1`). The smoke manifest covers all 19 `REQUIRED_CASES` with budget 64 and seed 17.

## Smoke run (default, offline)

Run `uv run python -m rco.benchmarks.cli --json`. It uses `benchmarks/smoke_manifest.json`, writes its cache and `report.json` under `benchmark-results/smoke`, performs no network access and downloads nothing. Re-runs report `cache_mode: "warm"` with cache hits; identical manifests produce identical logical rows.

## Full suite (opt-in)

Run `uv run python -m rco.benchmarks.cli --full`. The full suite expects a pinned `benchmarks/full_manifest.json`; nothing is fetched automatically and CI never downloads or runs it. Validation rejects non-offline manifests, unknown cases, checksum mismatches, missing licences or unpinned revisions before any fixture executes. Keep fetched data in `benchmark-data/`, results in `benchmark-results/`, and blind inputs separate from scorer-only oracle artifacts.
