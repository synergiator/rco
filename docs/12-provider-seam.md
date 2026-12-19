# Provider seam

The boundary that keeps RCO's search independent of where PRs come from. Written before the
GitHub provider exists, because two workstreams (M2 CP-SAT bounds, M4 GitHub ingestion) build
against it in parallel.

## The contract

```
Provider.resolve(repo) -> locator
Provider.snapshot(locator, config, base_ref) -> Snapshot
```

A provider is responsible for turning a user-supplied repository argument into a
:class:`~rco.models.Snapshot` whose `repo_path` is **an already materialised local Git
repository** containing the base commit and every PR head commit it reports.

Everything remote — authentication, pagination, fork refs, draft metadata, caching, tag
resolution — ends at the snapshot boundary. Consequences, all of them deliberate:

- `git_ops`, `verification`, `optimization`, `store` and `reporting` never import a provider.
- Adding a provider cannot change a search decision. The same commits produce the same selection
  regardless of how they were fetched (`tests/test_providers.py::test_seam_keeps_the_search_provider_agnostic`).
- The snapshot is serialisable and re-loadable, so a run can be replayed offline
  (`Snapshot.from_dict`, `Snapshot.snapshot_digest`).

## Selecting a provider

```yaml
repository:
  provider: local   # default
```

`rco.providers.select_provider` maps the declared name to a registered implementation. An
unregistered name raises `ProviderError`. It does **not** fall back to another provider: a
silent fallback would change what an optimization run means.

Registered providers: `local`. `github` is planned (M4) and currently fails closed with:

```
provider 'github' is not implemented; available providers: local
```

## Error taxonomy

Defined in `rco/errors.py` to avoid an import cycle (`runner` imports `providers`).

| Error | Meaning | CLI behaviour |
| --- | --- | --- |
| `ProviderError(RunError)` | this provider cannot pin this repository | exit 2, one line |
| `RunError` | the run cannot proceed | exit 2, one line |
| `ConfigError(ValueError)` | configuration unusable | exit 2, `configuration error:` |

`ProviderError` derives from `RunError` so no CLI entry point converts a bad repository argument
into a traceback.

## Frozen: the `Snapshot` / `PullRequest` fields

Both lanes consume this contract, so changes are deliberate and versioned, not incidental.

`Snapshot`: `schema_version`, `repo_path`, `repo_identity`, `base_ref`, `base_sha`,
`total_open_prs`, `git_version`, `created_at`, `prs`, `excluded`.

`PullRequest`: `id`, `ref`, `sha`, `title`, `changed_files`, `changed_lines`, `draft`.

`Exclusion`: `id`, `ref`, `reason`.

`tests/test_providers.py::test_snapshot_contract_fields_are_frozen` asserts the dataclass slots
and the serialised keys agree, so a field cannot be added to one and forgotten in the other.

## Evidence identity is the snapshot, not the provider name

The composite cache key is built from the snapshot digest, the candidate, the ordering policy,
the verification policy and the environment digest. The provider name is absent on purpose:
two providers that pin the same commits are asking the same question, so verified evidence must
carry over. Adding the provider to the key would discard every prior verification the first time
a repository is re-snapshotted through a different provider
(`tests/test_providers.py::test_switching_provider_keeps_evidence_for_identical_commits`).

What must **not** be absent from the key is anything that changes what the commits mean. If a
future provider can return a *different* commit for the same PR id — a force-pushed head, a
different base — that difference reaches the cache through `snapshot_digest`, which hashes the
base SHA and every head SHA.

## What each lane may change

| Lane | May edit | Must not edit |
| --- | --- | --- |
| A — M2 CP-SAT bounds | `optimization.py`, bound/provenance fields in `build_report`, `docs` | `providers/`, `git_ops.py` snapshot construction |
| B — M4 GitHub ingestion | `providers/github.py`, `providers/__init__.py` registry, provider config | `optimization.py`, `git_ops.integrate` |

The one file both will touch is `runner.py`, in disjoint regions: lane A edits `build_report`,
lane B edits `_snapshot_through_provider` and the provider-facing parts of `inspect_repository`.
That disjointness is the seam's main practical benefit.

## Adding a provider

1. Implement `name`, `resolve`, `snapshot` in `src/rco/providers/<name>.py`.
2. Ensure the returned `Snapshot.repo_path` contains base and all PR heads as real Git objects.
   Clone or fetch into a provider-owned cache; never mutate the user's worktree.
3. Record exclusions with reasons (`draft`, `unresolvable ref`, `duplicate PR id`, …). A PR that
   cannot be fetched must appear in `excluded`, never vanish from the counts.
4. Register it in `select_provider`.
5. Add the provider to the report's `repository.provider` by passing through
   `config.repository.provider` — the report already prints it.
6. Prove the offline property: replay from the persisted snapshot reproduces the same selection.
