# Benchmark workspace

See [protocol](../docs/07-benchmarks.md). Fixtures live in `rco.benchmarks.fixtures`; `benchmarks/fixture_catalogue.json` pins checksums, licence (`MIT`) and revision (`rco-synthetic-fixtures-v1`). The smoke manifest covers all 19 `REQUIRED_CASES` with budget 64 and seed 17.

## Smoke run (default, offline)

Run `uv run python -m rco.benchmarks.cli --json`. It uses `benchmarks/smoke_manifest.json`, writes its cache and `report.json` under `benchmark-results/smoke`, performs no network access and downloads nothing. Re-runs report `cache_mode: "warm"` with cache hits; identical manifests produce identical logical rows.

## Real oss-replay manifest (opt-in)

`benchmarks/cstp_oss_replay_manifest.json` pins a real public queue: `apache/cloudstack-terraform-provider`
at base `7d68f8118b9099d680cbdaebad55c233cee5071a` with 24 PR heads and an explicit container image
digest, running `fifo`, `greedy-small`, `random`, `adaptive` and `exact`
with the performance-stack stages enabled (`prefix_pruning`, `object_integration`, adaptive
Bayesian ranking with annealing proposals and overlap cost). The mirror is not committed; clone it
into gitignored `benchmark-data/cstp-rco` first. Measured comparison and reproduction steps are in
[docs/19-oss-replay-cstp-comparison.md](../docs/19-oss-replay-cstp-comparison.md).

## Full suite (opt-in)

Run `uv run python -m rco.benchmarks.cli --full`. The full suite expects a pinned `benchmarks/full_manifest.json`; nothing is fetched automatically and CI never downloads or runs it. Validation rejects non-offline manifests, unknown cases, checksum mismatches, missing licences or unpinned revisions before any fixture executes. Keep fetched data in `benchmark-data/`, results in `benchmark-results/`, and blind inputs separate from scorer-only oracle artifacts.
