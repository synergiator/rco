# Real oss-replay comparison: Apache CloudStack Terraform provider queue

Measured development result, not an independent evaluation. It exercises the performance-stack
search stages (adaptive/Bayesian ranking, prefix pruning, object integration, annealing proposals,
overlap cost) on a real public OSS pull-request queue through the offline `oss-replay` adapter.

## Pinned inputs

- Manifest: [`benchmarks/cstp_oss_replay_manifest.json`](../benchmarks/cstp_oss_replay_manifest.json)
- Upstream: `apache/cloudstack-terraform-provider`, Apache-2.0
- Base: `7d68f8118b9099d680cbdaebad55c233cee5071a`
- 24 PR head SHAs (PR 369 uses the documented fork ref `issue368-repro` because upstream
  `refs/pull/369/head` is stale), canonical queue order, seed 17, budget 24, ordering canonical
- Verification: container backend, policy `final`, `trusted_local: false`, image
  `127.0.0.1:5000/cstp-rco-golang@sha256:c8f13211b0b02ef4435f924e27b9fa68384acde5426393e7a153aaaa1cc66f27`
  (golang 1.23.12 plus `/opt/gomodcache` and warmed `/opt/gocache`), gates `make build` and
  `make test` with `GOPROXY=off GOTOOLCHAIN=local`
- Optimization block: `prefix_pruning: true`, `object_integration: true`, `exhaustive_limit: 24`,
  `adaptive: {rounds: 4, width: 8, bayesian: true, overlap_cost: 0.5, sampler: "anneal"}`
- Algorithms in one manifest: `fifo`, `greedy-small`, `random`, `adaptive`, `exact`

The mirror lives in gitignored `benchmark-data/cstp-rco`; nothing upstream is modified. The
image is host-local (arm64) and not published, so the digest is not portable to another host.

## Reproduce

```sh
git clone --mirror /path/to/cloudstack-terraform-provider benchmark-data/cstp-rco
git -C /path/to/cloudstack-terraform-provider fetch upstream \
  'refs/pull/349/head:refs/rco/pr/349' 'refs/pull/359/head:refs/rco/pr/359'
docker run -d --name cstp-registry -p 127.0.0.1:5000:5000 registry:2
# build golang:1.23-bookworm + /opt/gomodcache (from ~/go/pkg/mod) + warmed /opt/gocache,
# tag and push as 127.0.0.1:5000/cstp-rco-golang:warm, then record its digest above
uv run python -c "import json; from pathlib import Path; from rco.benchmarks import run_manifest; \
  m=json.loads(Path('benchmarks/cstp_oss_replay_manifest.json').read_text()); \
  run_manifest(m, output_dir=Path('benchmark-results/cstp'))"
```

## Measured comparison (one full run, 1078.9 s total wall)

| algorithm | status | outcome | selected | lower/upper | evals | elapsed s | Git merges | test steps | object candidates / steps | object fallbacks / rechecks | prefix reuses / steps | orders pruned |
| --- | --- | --- | ---: | --- | ---: | ---: | ---: | ---: | --- | --- | --- | ---: |
| fifo | UNKNOWN | PASS | 20 | 20 / 24 | 24 | 331.9 | 19 | 72 | 23 / 228 | 1 / 3 | 0 / 0 | 0 |
| greedy-small | UNKNOWN | PASS | 20 | 20 / 24 | 24 | 328.8 | 26 | 72 | 23 / 235 | 1 / 3 | 0 / 0 | 0 |
| random | FEASIBLE | PASS | 3 | 3 / 24 | 24 | 79.8 | 92 | 32 | 9 / 74 | 15 / 5 | 0 / 0 | 0 |
| adaptive | BUDGET_EXHAUSTED | PASS | 15 | 15 / 23 | 24 | 271.6 | 53 | 68 | 21 / 178 | 3 / 5 | 0 / 0 | 0 |
| exact | UNKNOWN | UNRESOLVED | 0 | 0 / 22 | 24 | 66.1 | 488 | 88 | 22 / 485 | 2 / 22 | 0 / 0 | 253 |

- `fifo` and `greedy-small` accept the same 20 PRs and produce identical tree
  `bd2ae52304d03b067dd9d23f363e95ac031229c0`; the rejected four are PR 153 (gofmt build
  failure), PR 253 (compile failure), PR 155 (merge conflict) and PR 359 (passes alone, fails
  in combination).
- `adaptive` reached 15 PRs in the same 24-evaluation budget, below the greedy baselines here.
  Its JSON row records `adaptive: {scorer: python, sampler: anneal, trials: 4, improvements: 1,
  operators: {external: 4}, observations: 5}`. This single budget excludes a claim that adaptive
  dominates greedy.
- `exact` with `prefix_pruning` (and object integration) made 488 real Git merges, rechecked 22
  negative object previews and pruned 253 ordered starts. Within budget 24 it closed the largest
  sizes by certified ordered prefixes but never reached a passing size, so `selected_ids` is
  empty and the certified upper bound tightened from 24 to 22. The plain no-pruning exact sweep
  made 7 merges and evaluated 6 orders in the same wall time with no cut.
- `oracle_optimum` and `oracle_gap_percent` are `null`: real history has no independent oracle,
  only certified bounds.
- Object integration accounts for most Git merges in the greedy/adaptive rows (19–26 real merges
  beside 23 object previews); `prefix_reuses` is 0 in every row because object previews bypass
  prefix reuse by design. Prefix reuse was observed in the separate budgeted/prefix probe runs
  (for example adaptive budget 4: 2 reuses / 2 steps).
- Verification coverage is `{setup, build, test} = true` for every PASS row. The exact row is
  UNRESOLVED (test step false) because budget 24 stopped before a complete passing order.

## Limits

- One development run on `spark-40c5` (linux/arm64, Docker 29.6.2, CPython 3.12). Rows are
  single observations, not repeated-run statistics. A second run of the same manifest
  (1076.2 s total) produced identical `selected_ids`, `tree_sha`, bounds and per-row
  merge/test/object/prefix counters; only elapsed seconds differed.
- The image is locally built and host-specific; the digest pins this host's replay, not a
  central artifact. On x86_64 `coder` the same queue previously ran (budget 8/30, without the
  new stages) at ~929 s and ~952 s with the older `cstp-rco-golang` image.
- `make test` is the provider's unit suite; the five `test-*.go` suites take under 5 s when the
  warmed build cache is seeded. Gate time is dominated by restoring `/opt/gocache`.
- The subsystem performs no upstream writes: the replayed clone's `refs/heads` and worktree are
  left untouched after each run.
