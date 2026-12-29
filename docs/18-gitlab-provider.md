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
