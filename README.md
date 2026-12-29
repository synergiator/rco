# RCO — Release Candidate Optimizer

Deterministic, language-agnostic discovery of the largest verified subset of concurrent pull
requests, under a declared merge and verification policy.

**The problem.** A repository with many open PRs has a combinatorial question that no merge
queue answers: *which set of these PRs can be shipped together, right now, verified?* The
obvious intuitions all fail. Two PRs that each pass can break each other. A failing pair can be
repaired by adding a third PR. Two orders of the same set can differ in outcome. RCO searches
that space, verifies every claim by actually merging and running the declared gates, and
reports **honest bounds** rather than an asserted optimum.

Status: **milestone 1 complete; M2 bounds and M4 GitHub ingestion landed** — a working vertical
slice with a CP-SAT-certified upper bound and two providers. See
[implementation status](docs/10-implementation-status.md) for exactly what works, what is
deliberately absent, and the measured results.

## What it does

```sh
# What is in this repository, and can it be verified at all?
rco inspect --repo /path/to/repo --config rco.yaml

# Find the largest verified release candidate.
rco optimize --repo /path/to/repo --config rco.yaml --mode budgeted --workers 8

# Verify one specific ordered candidate, independently of any search.
rco verify --repo /path/to/repo --config rco.yaml --candidate 12,7,31
```

Each run produces `report.json` and `report.md` plus a SQLite evidence cache, and exports the
freshly verified commit as a local Git ref (`refs/rco/verified/...`). Nothing is pushed, no
upstream branch is touched, and the source repository's working tree is never modified.
## The five ideas that make it correct

1. **Feasibility is not monotone.** A failing subset does not exclude its supersets, and two
   failing PRs can succeed together. RCO never prunes a superset from a failing subset.
2. **Evidence is scoped.** A conclusive failure excludes *that exact assignment*, expressed as
   a no-good `Σ(1−x_i for i∈S) + Σ x_i for i∉S ≥ 1`. Nothing wider.
3. **Inconclusive is not infeasible.** `TIMEOUT`, `INFRASTRUCTURE_FAILURE`, `FLAKY` and
   `UNRESOLVED` never support a proof.
4. **Search status is separate from verification.** `OPTIMAL` requires a sound proof within the
   declared policy; a verified incumbent without such a proof is `FEASIBLE` with a certified
   gap. An unverified candidate is never exported as `PASS`.
5. **The base must pass first.** A failing base blocks optimization instead of producing an
   optimistic result.

## What the ordering policy actually buys

For ordinary content edits, Git's three-way merge is order-symmetric: merging A-then-B and
B-then-A produce identical trees, and modify/delete conflicts fail in both directions. Ordering
therefore matters through the *intermediate* states, which is what the `incremental` policy
checks. Measured on a six-PR fixture: `incremental` reaches 3 PRs in canonical order and 4 with
permutation search, because only a non-canonical order has a buildable prefix chain. Under
`final` both reach 4. That is the difference between canonical exactness and
permutation-global exactness, and RCO reports which one it established.

## Installation

Prerequisites: Linux, Python 3.12+, Git, [uv](https://docs.astral.sh/uv/). A Docker-compatible
backend is needed only for `verification.backend: container`.

```sh
uv sync --group dev
uv run rco --help
uv run pytest
uv run ruff check .
uv run python examples/demo.py   # end-to-end demo, six PRs, four interaction types
```

## Configuration

Verification is *declared*, never inferred. RCO will not report `PASS` because it guessed a
test command — an empty gate list produces `UNRESOLVED`. A `PASS` requires at least one
acceptance gate: `build` or `test`. `setup` provisions the environment and does not count as a
verdict, so a setup-only configuration is `UNRESOLVED` and blocks `rco inspect`. A build-only
configuration is reported as `build-verified` (`tested: false`), not as tested.

```yaml
version: 1
repository:
  provider: local               # local | github | gitlab
  base: main
  include_drafts: false
  # github:                     # github provider only
  #   cache_dir: .rco/github-cache
  #   remote: https://github.com/{owner}/{name}.git
  #   token_env: GITHUB_TOKEN
  # gitlab:                     # gitlab provider only (gitlab.com or self-managed HTTPS)
  #   instance: https://gitlab.com
  #   cache_dir: .rco/gitlab-cache
  #   token_env: GITLAB_TOKEN
verification:
  policy: final                 # final | incremental
  backend: local                # local | container
  image: python:3.12-slim       # container backend only
  image_digest: sha256:...      # pin for reproducible cache identity
  setup: []
  build: ['python -m compileall -q src']
  test:  ['python -m pytest -q']
  timeout_seconds: 600
  attempts: 2                   # >1 detects flaky gates
optimization:
  mode: budgeted                # exact | budgeted
  ordering: canonical           # canonical | permutation
  workers: 8
  max_evaluations: 1000
  seed: 20260101
  relations:                    # declared problem constraints, not heuristics
    - {kind: incompatible, prs: ['12', '31']}
    - {kind: depends_on, prs: ['31', '12']}
resources:
  cpu_per_worker: 2
  memory_mb_per_worker: 4096
  network: false
```

Candidate PRs come from `refs/heads/pr/<id>` in a local repository, or from GitHub with
`provider: github` (`rco inspect --repo owner/name`), which mirrors `refs/pull/<n>/head` into a
provider-owned clone. Without `GITHUB_TOKEN` the GitHub provider cannot tell merged or closed PRs
from open ones, and says so in the snapshot notes. GitLab works the same way with
`provider: gitlab` (`rco inspect --repo group/subgroup/project`, nested namespaces and HTTPS URLs
accepted): open MRs are listed per target branch over the API, each `refs/merge-requests/<iid>/head`
is fetched into a per-snapshot bare cache and checked against the API SHA, and drafts and
include/exclude filters use numeric IIDs. A read-only `GITLAB_TOKEN` (`read_api`,
`read_repository`) is needed for private projects; the official GitLab merge train (MR queue order,
stale-aware comparison, offline queue replay) and explicit dependency/closing-issue advice are
read-only helpers, never merge authorization ([gitlab provider](docs/18-gitlab-provider.md)).
Relations accept `must_include`, `must_exclude`, `incompatible`, `depends_on` and `group`.

## Results from the synthetic fixtures

Every case below is a real Git repository with real merges and real test runs; the assertions
are in `tests/test_integration.py`.

| Fixture | Interaction | Selected | Status |
| --- | --- | --- | --- |
| all-compatible | none | 3 of 3 | `OPTIMAL` |
| textual-conflict | two PRs edit the same line | 2 of 3 | `OPTIMAL` |
| semantic-conflict | merge clean, cross-module invariant broken | 1 of 2 | `OPTIMAL` |
| non-monotonic-repair | `{1,2}` fails, `{1,2,3}` passes | 3 of 3 | `OPTIMAL` |
| jointly-green | each PR fails alone, both pass together | 2 of 2 | `OPTIMAL` |
| order-dependent | rename then consume | 2 of 2 | `OPTIMAL` |
| one-broken | a PR that fails its own gates | 1 of 2 | `OPTIMAL` |

The non-monotonic and jointly-green cases are the ones a pairwise-only MIS model gets wrong.

## Design

```
provider → immutable snapshot → optimizer → scheduler → isolated Git merge
        → verification → evidence/cache → optimizer → verified RC + report
```

| Module | Responsibility |
| --- | --- |
| `models.py` | typed contracts: `Snapshot`, `PullRequest`, `Candidate`, `Evaluation`, `Outcome`, `Status` |
| `providers/` | where PRs come from: `local`, `github` and `gitlab`, selected by name, always yielding a local repository ([seam](docs/12-provider-seam.md), [github](docs/14-github-provider.md), [gitlab](docs/18-gitlab-provider.md)) |
| `config.py` | declared policy, validation, config and environment digests |
| `git_ops.py` | snapshot pinning, worktree isolation, ordered integration, ref/bundle export |
| `verification.py` | declared gates, local and container backends, outcome classification |
| `optimization.py` | relations, bounds, greedy baselines, exhaustive reference, adaptive search |
| `solver.py` | CP-SAT certified upper bound with constraint provenance ([model](docs/13-cp-sat-bounds.md)) |
| `store.py` | SQLite evidence cache, run persistence and search checkpoints with composite identity |
| `runner.py` | orchestration, fresh re-verification, report building and rendering |
| `cli.py` | `inspect`, `optimize`, `verify`, `resume`, `report` |

Further reading: [formal model](docs/01-formal-model.md),
[architecture](docs/02-architecture.md), [git integration](docs/03-git-integration.md),
[verification](docs/04-verification.md), [optimization](docs/05-optimization.md),
[runtime state](docs/06-runtime-state.md), [benchmarks](docs/07-benchmarks.md),
[roadmap](docs/08-roadmap.md), [references](docs/09-references.md),
[implementation status](docs/10-implementation-status.md), [provider seam](docs/12-provider-seam.md),
[CP-SAT bounds](docs/13-cp-sat-bounds.md), [GitHub provider](docs/14-github-provider.md),
[checkpointed resume](docs/15-checkpointed-resume.md), [GitLab provider](docs/18-gitlab-provider.md).

## Safety

PR code is untrusted. The container backend runs gates with `--network none`, dropped
capabilities, `no-new-privileges`, PID/CPU/memory limits and a bind-mounted worktree only.
Ordinary container isolation is not a complete hostile-code boundary; run it on disposable
workers. Verification never invokes repository CI scripts or Git hooks.

## License

MIT. See [LICENSE](LICENSE).

## Decisions

Design decisions and the cost each accepts are recorded in
[docs/11-decisions.md](docs/11-decisions.md).

## Opt-in performance experiments

Run profiling is under `accounting.profile` in the JSON report. Search and integration
experiments are disabled by default. Keep your existing repository and verification
configuration and choose **one** of these optimization sections.

Stream the exact reference domain with ordered prefix cuts on small queues:

```yaml
optimization:
  mode: exact
  prefix_pruning: true
  workers: 2
```

Try adaptive search on larger queues, with separate switches for the experimental backends:

```yaml
optimization:
  mode: budgeted
  max_evaluations: 100
  object_integration: false  # opt in for final policy with repeatable gates
  adaptive:
    rounds: 16              # shares the evaluation budget
    width: 24
    bayesian: true
    scorer: python          # rust needs the optional wheel
    sampler: "off"          # anneal or qaoa for offline experiments
    overlap_cost: 1.0
```

`qaoa` simulates small circuits locally. It uses no quantum service. Object previews
can execute failed gates again to confirm negative evidence. Fresh verification always
uses ordinary worktrees. Start experiments in a new output directory. New optimization
settings change the resume digest, including when upgrading from a pre-experiment build.

See [measured comparisons and limitations](docs/10-implementation-status.md#shared-hunk-ranking-and-paired-comparison)
and the [optional Rust build](native/ranking/README.md).
