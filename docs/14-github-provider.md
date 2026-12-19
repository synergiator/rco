# GitHub provider

Milestone 4, ingestion half. Turns `owner/name` into a local Git repository containing the base
commit and every pull-request head, then builds the `Snapshot` from it. The contract it satisfies
is [`12-provider-seam.md`](12-provider-seam.md); nothing downstream learns that the commits came
from GitHub.

```sh
export GITHUB_TOKEN=...          # optional; unlocks PR state, draft flags and PR titles
rco inspect --repo pallets/itsdangerous --config rco.yaml
rco optimize --repo https://github.com/pallets/itsdangerous --config rco.yaml
```

Accepted repository arguments: `owner/name`, `https://github.com/owner/name`,
`https://github.com/owner/name.git`, `git@github.com:owner/name.git`,
`ssh://git@github.com/owner/name.git`. Anything else is a `ProviderError` (CLI exit 2, one line,
no traceback): a local path, a URL for another host, an extra path segment, an empty string.

## How it fetches

```
git init --bare <cache>            # once, per <host>/<owner>/<name>
git fetch origin                   # every snapshot
    +refs/heads/*:refs/remotes/origin/*
    +refs/pull/*/head:refs/rco/pull/*
```

* **One fetch, two refspecs.** `refs/pull/<n>/head` is what GitHub advertises for every pull
  request, fork heads included, and it is readable anonymously over HTTPS. No token is needed to
  obtain *commits*; the leading `+` means a force-pushed head is updated rather than rejected.
* **No pagination on the wire.** `git fetch` with a wildcard refspec transfers every matching
  ref in one exchange, so "paginated ingestion" costs one round trip for the ref set. The REST
  API, when used, is paginated at 100 PRs per page and capped at `MAX_API_PAGES` (50, i.e. 5000
  PRs); hitting the cap is reported in the provider notes rather than silently truncating.
* **Base.** `refs/remotes/origin/<base>`, then `<base>` as a SHA, then `<base>` as any rev. A
  missing base is a `ProviderError` listing the branches that *were* fetched.
* **Metadata.** Changed files and changed lines come from `git diff <base>...<head>` through
  `git_ops.changed_files` / `git_ops.changed_lines`, and the fallback title is
  `git_ops.commit_subject` — the same functions the local provider uses over
  `refs/heads/pr/*`. Identical commits therefore produce identical `PullRequest` records.
* **No user worktree is touched.** The cache is a bare repository at a configured path; the
  inspected repository is only ever read. A test asserts the source repository's refs and
  working tree are byte-identical before and after a snapshot.

### Cache policy

| Setting | Default | Meaning |
| --- | --- | --- |
| `repository.github.cache_dir` | `.rco/github-cache` | Root of the provider-owned bare clones; one per `<host>/<owner>/<name>.git`. Relative paths resolve against the working directory. `.rco/` is gitignored. |
| `repository.github.remote` | `https://github.com/{owner}/{name}.git` | Remote template. `{owner}` and `{name}` are required. |
| `repository.github.api` | `true` | Query the REST API when a token exists. `false` forces Git-only metadata. |
| `repository.github.token_env` | `GITHUB_TOKEN` | Name of the environment variable holding the token. |
| `repository.github.api_base` | `https://api.github.com` | REST root, for GitHub Enterprise. |
| `repository.github.hosts` | `[]` | Extra hosts accepted in a repository URL, on top of the remote template's host. |

**Refresh policy: every `snapshot()` fetches.** There is no time-based reuse, so a snapshot can
never report a ref the remote has already moved or withdrawn. `--prune` drops withdrawn heads,
`--force` accepts force-pushes. Because the cache is a bare clone, a repeat call pays only the
incremental transfer.

Measured cost is dominated by metadata, not by the network, so titles and diffs are memoised in
`<cache>.metadata.json` next to the clone, keyed by SHA (`head` for the subject,
`base:head` for the diff). A changed SHA is a different key, so the memo cannot go stale; it
turns a repeat snapshot over 315 PRs from 4.3 s to 1.0 s. A read-only cache directory still
works, just slower.

## Token handling

The token is read from `repository.github.token_env` at call time and used for exactly two
things: the `Authorization: Bearer …` header on REST requests, and redaction of error text.
It is never written to the snapshot, the report, the store, a log line or a printed URL. Two
tests pin this: with a token in the environment, `snapshot.to_dict()`, `report.json` and
`report.md` must not contain it, and an API failure that echoes the credential must come back
redacted. A credential embedded in a remote URL
(`https://x-access-token:<token>@host/...`) is stripped from every error message as well.

A token is **not required**. Without one the provider still ingests every head, with the
limitation below.

## The open / merged / closed limitation

`refs/pull/<n>/head` survives a merge and a close. Git alone therefore cannot tell an open PR
from a merged or closed one, and cannot tell a draft from a ready-for-review PR. The provider
does not guess:

* **Without a token (or with `api: false`)** every advertised head is included. `total_open_prs`
  counts *advertised heads*, not open PRs, and the snapshot's `notes` say so explicitly:

  > no GITHUB_TOKEN in the environment: PR state (open, merged or closed), the draft flag and
  > API titles are unavailable, so every advertised refs/pull/<n>/head is a candidate; titles
  > are head commit subjects

  These notes are appended to `report.search.notes` (so they appear in `report.md`) and to
  `findings` in `rco inspect`. A run that optimized over merged PRs says so in its own report.
* **With a token** the provider pages `GET /repos/{owner}/{name}/pulls?state=all`, and:
  * merged PRs are excluded with reason `merged PR`,
  * closed-but-unmerged PRs with reason `closed PR`,
  * drafts with reason `draft` unless `include_drafts: true`,
  * `total_open_prs` counts the `open` PRs the API reports,
  * titles and `draft` flags come from the API,
  * an open PR whose head ref was not advertised is excluded with reason
    `open PR without an advertised head ref` — it does not vanish,
  * a head ref the complete API listing does not know is excluded with reason
    `not reported by the GitHub API (deleted or inaccessible)`.
* **If the API fails** (403, 401, non-JSON, transport error) the provider degrades to the
  Git-only behaviour above, one note per cause, and the run continues. A rate limit therefore
  produces a report that says which guarantee was lost, never a silent widening of the
  candidate set.

The consequence to keep in mind: on a repository with many merged PRs, a token-less run will
report a much larger candidate population than the true open queue, and the search will be told
to consider it. Before a token-less run, filter with `repository.include` / `exclude`, or accept
the caveat carried in the report.

## GitHub Enterprise

Point both templates at the appliance host. `repository.github.hosts` is not needed when the
locator uses the same host as the remote template:

```yaml
repository:
  provider: github
  github:
    remote: https://git.example.com/{owner}/{name}.git
    api_base: https://git.example.com/api/v3
    token_env: GHE_TOKEN
```

`resolve` then accepts `https://git.example.com/team/service` and rejects
`https://github.com/team/service`, because a host the provider cannot fetch from would otherwise
be quietly rewritten onto the configured remote. `git@git.example.com:team/service.git` is
accepted for the same host.

## Configuration

```yaml
repository:
  provider: github
  base: main
  include_drafts: false
  include: []          # PR ids; when non-empty, everything else is excluded with a reason
  exclude: []
  github:
    cache_dir: .rco/github-cache
    remote: https://github.com/{owner}/{name}.git
    api: true
    token_env: GITHUB_TOKEN
    api_base: https://api.github.com
    hosts: []
```

`GitHubConfig` uses `extra="forbid"` like the rest of the configuration: an unknown key under
`repository.github` is a configuration error, not a silently ignored setting. Declaring the
sub-mapping with `provider: local` is accepted and inert.

## Measured results

Run on the development host (Git 2.43.0, Python 3.12), anonymous HTTPS, no token, cache on a
local filesystem:

| Repository | PR heads | First snapshot | Repeat snapshot | Cache size |
| --- | --- | --- | --- | --- |
| `pallets/itsdangerous` | 315 | 4.8 s | 1.0 s | 2.6 MB (2.5 MB bare clone + 60 KB metadata memo) |

Breakdown of the first snapshot: fetch 0.44 s for all 315 heads plus the default branch,
metadata derivation 3.2 s over 315 diffs (now memoised), the remainder Git plumbing. The repeat
snapshot includes an incremental fetch and derives nothing.

The high PR count also illustrates the limitation above: 315 advertised heads is not 315 open
PRs. Without a token the provider includes all of them and says so in the report.

## Tests

`tests/test_github_provider.py` (45 hermetic tests, one opt-in network test).

* **Hermetic by construction.** Nothing in the default suite reaches the network. The fixture is
  a real bare repository under `<tmp>/owner/name.git` used as the git remote, with
  `refs/pull/<n>/head` refs created by `git update-ref`. The provider is pointed at it through
  the ordinary `{owner}/{name}` remote template, so the tested code path is the production one.
* **The seam contract.** `repo_path` is a real local repository; `git cat-file -e <sha>^{commit}`
  succeeds for the base and every reported head; `canonical_ids` is ordered; exclusions carry
  reasons; the source repository is untouched.
* **Cache policy.** A new remote head appears on re-snapshot; a withdrawn head disappears from
  the mirror. Both use the same cache repository.
* **Duplicate refs.** `refs/pull/003/head` and `refs/pull/3/head` collapse onto PR 3; the
  canonical spelling wins and the other is recorded as a duplicate exclusion.
* **`resolve` normalisation** for `owner/name`, HTTPS, `.git`, SSH and Enterprise forms;
  rejection of local paths, other hosts, extra segments and empty input.
* **Token handling.** A leaking API failure and an embedded URL credential are both redacted —
  in error messages and in the rejection of a locator that carries userinfo; the token is
  absent from the snapshot, the notes, `report.json` and `report.md`.
* **The payoff.** `run_optimize` with `repository.provider: github` over the `file://`-style
  fixture remote produces the same `selected_prs`, the same eligible-PR set and the same search
  status as the local provider over the same commits.
* **Live path.** `test_live_github_repository` is marked `network` and additionally skipped
  unless `RCO_NETWORK=1` is set:

  ```sh
  RCO_NETWORK=1 uv run pytest -q -m network
  ```

  It resolves, fetches and materialises a real public repository and asserts every reported head
  is a local commit. Normal CI never depends on it.

## Accepted ADR

Recorded as **ADR-012** in [`11-decisions.md`](11-decisions.md), together with the reason the
token-free limitation is published rather than guessed away.

**Untrusted PR state is fetched as Git refs; the REST API only annotates.**

**Decision.** The GitHub provider materialises commits with one wildcard `git fetch` of
`refs/pull/*/head` into a provider-owned bare clone, and uses the REST API solely to add
what Git cannot express: state (open/merged/closed), the draft flag and the PR title. Same
head refs, same commit reachability. `git_ops` metadata functions and the local-`refs` path are
shared with the local provider, so a `PullRequest` for a given `(base, head)` pair is
identical whichever provider produced it. When the API is unavailable the snapshot degrades to
Git-only, is **wider** (merged and closed heads included) and carries that fact in
`report.search.notes` and `inspect.findings`.

**Reason.** A token requirement would exclude the common case (public repositories, CI
without secrets) and make reproducibility depend on a secret. Anything that can be derived
from immutable SHAs is derived locally and cached by SHA, so the derivation cannot go stale.
The one thing Git genuinely cannot know — whether a head is still an open PR — is either
answered by the API or declared as unknown; it is never guessed. Over-reporting candidates is
the failure direction that keeps RCO's invariant ("never claim an optimum without proof")
intact: an unverified extra candidate cannot make a reported result wrong, only weaker.

**Cost.** A token-less snapshot of a busy repository includes merged and closed heads, so the
search space is larger than the open queue and reports must be read with the caveat attached.
The cache holds a full bare clone (2.5 MB for a small project; proportionally more for a large
one) plus a metadata memo. The API path is exercised only against a fake transport in the
default suite; the real path is the opt-in `network` test.
