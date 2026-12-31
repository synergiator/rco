# GitLab provider

The existing provider seam is sufficient: RCO ingests project-local MR IIDs as candidate IDs,
then optimizes immutable Git commits using the same engine as the local and GitHub providers.

```yaml
version: 1
repository:
  provider: gitlab
  base: main
  gitlab:
    instance: https://gitlab.com
    token_env: GITLAB_TOKEN
    cache_dir: .rco/gitlab-cache
verification:
  backend: container
  image: python:3.12-slim
  test: ["python -m unittest discover"] # replace with the project's real gates
```

`rco inspect --repo group/subgroup/project --config rco.yaml` accepts nested namespaces and
HTTPS URLs matching the configured instance. A self-managed installation is supported with its
own HTTPS instance URL (including an optional relative URL prefix). Public projects need no
token when both API and Git access are public; private projects require a token authorized for
`read_api` and `read_repository`. Set the token in the environment, not YAML or a Git URL.

Open MR metadata is fetched via the project-scoped API (`state=opened`, `scope=all`,
`target_branch`), then each eligible target-project `refs/merge-requests/<iid>/head` is fetched
and checked against the API's head SHA. This supports fork MRs without cloning source forks.
Drafts and include/exclude filters use numeric IID strings. An API error, missing head,
truncated listing or changed membership/SHA aborts rather than optimizing an incomplete set.
A separate bare local repository per successful snapshot preserves the objects for resume;
remove old caches only after dependent runs have been retired. This prioritizes correctness
and isolation over fetch throughput. Pagination is bounded; GitLab does not offer a transactional
API/Git snapshot, so the double read detects races but cannot guarantee atomicity.

Only branch bases are supported initially. No approval or merge readiness claims are made;
RCO uses its declared integration semantics, which may differ from GitLab's squash/rebase/FF
policies. No write scopes or API mutations. Local execution is refused unless explicitly opted
into, as for GitHub. The local mirror override is a fixture/development setting only.

References: https://docs.gitlab.com/api/merge_requests/ ;
https://docs.gitlab.com/user/project/merge_requests/merge_request_troubleshooting/ ;
https://docs.gitlab.com/security/tokens/access_token_scopes/ .

## Run RCO on a GitLab runner (advisory component)

`templates/rco.yml` is a CI/CD component with inputs for the job name, stage, config path and
an immutable, maintainer-supplied RCO runner image. See `examples/gitlab/` for configuration
and an example include. For a released GitLab component, use a pinned version of its component
repository; the example is a local include, not a published catalog item.

The job runs only for scheduled or manually initiated pipelines on the protected default branch.
It does not run in fork/MR pipelines, does not gate merges, and retains only JSON/Markdown reports.
The configured instance must match the target GitLab instance; set it explicitly in YAML for
self-managed installations. `GITLAB_TOKEN` should be masked/protected and read-only.

Use a dedicated runner and an image that contains RCO, Git and the required verification backend.
The stock application Dockerfile is not an all-in-one verification runner. For container gates,
provision an isolated, preferably rootless container runtime explicitly; do not expose a host
Docker socket or sensitive network/credentials to untrusted candidate code. Local gates are
appropriate only for trusted changes with the explicit existing opt-in. Component eligibility
rules do not by themselves create a sandbox. The CI component is advisory; no push, no MR writes.

The template was checked as YAML and its security-relevant rule/artifact properties tested
locally. A real GitLab CI lint and runner smoke test are still required.

## Independent CI confirmation (hybrid handoff)

The first hybrid integration intentionally does not trigger remote pipelines during the search.
An operator can transfer the final verified candidate as a Git bundle to a second, independent
runner job, avoiding speculative pushes or write tokens. `examples/gitlab/hybrid-ci.yml` is an
opt-in example, not part of the default component. The worker must be trusted, have its own
maintainer-defined `rco-confirm.yaml`, and use appropriate isolation. Use private projects and
restricted artifact access: a full bundle can disclose source history.

```sh
python -m rco.gitlab_handoff pack --report .rco-results/report.json \
  --repo /path/to/snapshot.git --output handoff
python -m rco.gitlab_handoff confirm --source handoff \
  --config rco-confirm.yaml --output confirmation.json
```

Packing checks the local immutable export ref, RC commit and tree. The confirmation worker
checks the bundle hash and imported commit/tree before freshly checking out each attempt and
running the trusted gates. It supports final-policy gates only; incremental-policy confirmation
would need to verify every intermediate state. A differing outcome across attempts is FLAKY.
The receipt records its own verification contract, and never modifies optimizer evidence,
optimality, or merge readiness. It is not a signature or proof of artifact authenticity; trust
in the CI artifact channel and worker is required. Remote search-time dispatch and budgeted
asynchronous scheduling remain a separate future feature.

## Merge train advisor

The optional `rco.gitlab_train` module reads the target branch's active queue, sorted by train
car ID (not MR IID). It fails closed if the API is unavailable or the train is empty. GitLab's
merge trains API requires an eligible tier and role. Plan mode emits only a config patch:

```sh
python -m rco.gitlab_train --repo group/project --config rco.yaml > train-plan.json
```

Apply the `repository_patch` to the trusted config, then run `rco optimize` with that config.
Use incremental verification and guided/permutation ordering when investigating reorderings.
Compare the resulting report against a fresh train and pinned snapshot:

```sh
python -m rco.gitlab_train --repo group/project --config rco.yaml --report .rco/report.json
```

The comparison rejects stale base/eligible head/eligible cohort identities and non-fresh verdicts. It reports
queue differences, deferred IIDs (not proof of incompatibility), and the cumulative prefixes
associated with failed pipelines. It does not change train membership or assert that all GitLab
merge policies are satisfied. Native pipeline status is context, never a proof-producing input.
The REST list provides order via ascending car ID; read-only access may be unavailable on
lower tiers. Each car carries GitLab's train-level `status` (`idle`/`fresh`/`stale`)
separately from its pipeline status; it is surfaced in `observed_train` and an absent value
stays `null`. An empty active list is probed against the project setting,
`merge_trains_enabled`: a false or absent setting fails with "merge trains are not enabled for
this project (Premium tier or Maintainer role)" rather than "no active train MRs"; an
inconclusive probe leaves the list empty so `scope_config` still fails closed. The probe is
skipped when the list is non-empty. See https://docs.gitlab.com/api/merge_trains/ and
https://docs.gitlab.com/ci/pipelines/merge_trains/ .

## Replay a queue observation offline

`python -m rco.gitlab_replay --repo group/project --config rco.yaml --output train.json`
freezes the current active queue and exact Git snapshot into an existing `oss-replay` manifest.
The manifest has an explicit `queue_order` array (not JSON object key order). Keep the pinned
bare cache alongside the manifest; its absolute `repository` path can be updated after copying
that cache to a different machine. Use the existing offline benchmark command/adapter to replay
FIFO versus adaptive RCO under the same budget and gates. Only settings supported by the replay
adapter are accepted; a complex environment or custom resources are rejected, not silently
simplified. For a real historical train, capture the immutable observation before it changes;
current API state is not a reconstruction of past MR heads. The FIFO baseline is RCO's greedy
simulation of a queue, not a simulator of GitLab's entire pipeline scheduler.

Measured synthetic Git fixture (`test_frozen_queue_beats_fifo_with_reordering`): an observed
queue `[2,1]` has a consumer preceding its required symbol rename. Under the same incremental
policy and 12-evaluation budget, FIFO selects `[1]`, exhaustive permutation search finds
`[1,2]`. This is a fixture-level feasibility demonstration, not production performance evidence.
The replay reports no invented historical oracle.

## Explicit dependencies and issue links (advisory)

`python -m rco.gitlab_dependencies --repo group/project --config rco.yaml` reads GitLab's
explicit MR blockers and closing issue links. Same-project, same-target open blockers with
matching pinned SHAs can be proposed as existing RCO `depends_on` relations. A maintainer
must review and explicitly merge these policy constraints into trusted configuration; the
optimizer never consumes them automatically. Hidden, inaccessible, cross-project and changed
blockers are identified separately rather than silently converted into false constraints.
Merged blockers are treated as satisfied GitLab governance state, not experimental evidence.
Issue links and labels provide context only. Weighted objectives, epics, work-item coverage,
and organization-wide dependency optimization require further domain-model changes.
