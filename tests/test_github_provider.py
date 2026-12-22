"""Tests for the GitHub provider.

Everything except the ``network``-marked case runs against a **local bare repository used as a
git remote**. That is the point of the design: GitHub's wire protocol, the refspecs, ref pruning
and the cache policy are exercised for real, without a token and without a network.

The fixture remote reproduces what GitHub advertises for a repository with pull requests:

* ``refs/heads/main`` — the base branch,
* ``refs/pull/<n>/head`` — one ref per PR; GitHub advertises fork heads the same way,
* optionally ``refs/pull/<n>/merge``, which the provider deliberately ignores.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from rco.config import GitHubConfig, RunConfig
from rco.errors import ProviderError
from rco.models import Snapshot
from rco.providers import Provider, select_provider
from rco.providers.github import PULL_NAMESPACE, GitHubProvider
from rco.runner import inspect_repository, run_optimize
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND

# -- helpers ---------------------------------------------------------------------------


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **fixtures.FIXED_ENV, "GIT_CONFIG_GLOBAL": "/dev/null"},
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr}")
    return completed.stdout


def make_remote(destination: Path, source: Path, refs: dict[str, str]) -> Path:
    """Bare mirror of ``source`` at ``<destination>/owner/name.git`` with extra refs.

    The two-segment layout is deliberate: the provider's remote template substitutes
    ``{owner}`` and ``{name}``, so tests drive it through a normal ``owner/name`` locator and
    never through a test-only shortcut.
    """
    remote = destination / "owner" / "name.git"
    remote.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "--bare", "-q", str(source), str(remote)], check=True)
    for name, target in refs.items():
        git(remote, "update-ref", name, target)
    return remote


#: Deliberately not ``GITHUB_TOKEN``, so a token in the developer's environment cannot turn a
#: hermetic test into a network call.
TEST_TOKEN_ENV = "RCO_TEST_GITHUB_TOKEN"


def remote_settings(remote: Path, cache: Path, **overrides) -> GitHubConfig:
    """Settings driving the provider at a fixture remote.

    ``api`` defaults to true so the git-only degradation path is exercised; with no token in
    the injected environment the provider never opens a socket.
    """
    template = str(remote.parent.parent) + "/{owner}/{name}.git"
    payload = {
        "remote": template,
        "cache_dir": str(cache),
        "token_env": TEST_TOKEN_ENV,
        "api": True,
    }
    payload.update(overrides)
    return GitHubConfig(**payload)


def provider(settings: GitHubConfig, environ: dict[str, str] | None = None) -> GitHubProvider:
    return GitHubProvider(settings=settings, environ=environ or {})


def run_config(settings: GitHubConfig, **repository) -> RunConfig:
    return RunConfig.model_validate(
        {
            "repository": {"provider": "github", "github": settings.model_dump(), **repository},
            "verification": {
                "backend": "local",
                "test": [PYTEST_COMMAND],
                # Remote provider snapshots are untrusted code; tests exercising the local
                # backend over such a snapshot opt in explicitly (RCO-08).
                "allow_untrusted_local": True,
            },
            "optimization": {"workers": 1, "max_evaluations": 40},
        }
    )


@pytest.fixture
def remote_repo(repo_factory, tmp_path):
    """Fixture repository plus a bare remote advertising its PR branches as pull refs."""
    repo = repo_factory(fixtures.build_all_compatible)
    remote = make_remote(
        tmp_path,
        repo.path,
        {f"refs/pull/{n}/head": f"refs/heads/pr/{n}" for n in ("1", "2", "3")},
    )
    return repo, remote


# -- locator normalisation -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "owner/name",
        "owner/name.git",
        "https://github.com/owner/name",
        "https://github.com/owner/name.git",
        "https://github.com/owner/name/",
        "git@github.com:owner/name.git",
        "ssh://git@github.com/owner/name.git",
        "  owner/name  ",
    ],
)
def test_resolve_normalises_github_locators(raw):
    assert GitHubProvider().resolve(raw) == "owner/name"


@pytest.mark.parametrize(
    "raw",
    [
        "/tmp/somewhere/repo",
        "../repo",
        "https://gitlab.com/owner/name",
        "git@gitlab.com:owner/name.git",
        "owner",
        "owner/name/extra",
        "https://github.com/owner",
        "",
        "git@github.com:owner/name/extra.git",
    ],
)
def test_resolve_rejects_non_github_input(raw):
    with pytest.raises(ProviderError):
        GitHubProvider().resolve(raw)


def test_resolve_honours_configured_enterprise_host():
    settings = GitHubConfig(remote="https://github.example.com/{owner}/{name}.git")
    resolved = GitHubProvider(settings=settings).resolve(
        "https://github.example.com/team/service.git"
    )
    assert resolved == "team/service"
    with pytest.raises(ProviderError, match="host"):
        GitHubProvider(settings=settings).resolve("https://github.com/team/service")


def test_provider_is_registered_and_satisfies_the_protocol():
    config = RunConfig.model_validate({"repository": {"provider": "github"}})
    selected = select_provider(config)
    assert isinstance(selected, GitHubProvider)
    assert isinstance(selected, Provider)
    assert selected.name == "github"


# -- snapshot materialisation ----------------------------------------------------------


def test_snapshot_materialises_every_reported_head(remote_repo, tmp_path):
    repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings).snapshot("owner/name", RunConfig().repository, "main")

    root = Path(snapshot.repo_path)
    assert root.is_dir()
    assert root != repo.path
    assert not root.is_relative_to(repo.path)
    # Materialised: the base and every reported head are real local commit objects.
    for sha in (snapshot.base_sha, *(pr.sha for pr in snapshot.prs)):
        git(root, "cat-file", "-e", f"{sha}^{{commit}}")
    assert snapshot.base_sha == repo.head("main")
    assert snapshot.canonical_ids == ("1", "2", "3")
    assert [pr.sha for pr in snapshot.prs] == [
        repo.head("pr/1"),
        repo.head("pr/2"),
        repo.head("pr/3"),
    ]
    assert all(pr.ref.startswith("refs/pull/") for pr in snapshot.prs)
    assert all(pr.title.startswith("pr ") for pr in snapshot.prs)
    assert all(pr.changed_files for pr in snapshot.prs)
    assert snapshot.excluded == ()
    assert snapshot.git_version.startswith("git version")


def test_snapshot_ignores_plain_branches(remote_repo, tmp_path):
    """Only pull refs are candidates; the remote's pr/* branches must not leak in."""
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    refs = {pr.ref for pr in snapshot.prs}
    assert refs == {"refs/pull/1/head", "refs/pull/2/head", "refs/pull/3/head"}
    mirror = git(Path(snapshot.repo_path), "for-each-ref", PULL_NAMESPACE)
    assert "refs/heads" not in mirror


def test_snapshot_does_not_touch_the_source_repository(remote_repo, tmp_path):
    repo, remote = remote_repo
    status_before = git(repo.path, "status", "--porcelain")
    refs_before = git(repo.path, "for-each-ref", "--format=%(refname) %(objectname)")
    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings).snapshot("owner/name", RunConfig().repository, "main")

    assert git(repo.path, "status", "--porcelain") == status_before
    assert git(repo.path, "for-each-ref", "--format=%(refname) %(objectname)") == refs_before
    # The cache is the provider's own bare clone, at the configured path.
    cache_root = tmp_path / "cache" / "github.com" / "owner" / "name.git"
    assert Path(snapshot.repo_path) == cache_root


def test_snapshot_records_filters_as_exclusions(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    repository = RunConfig.model_validate(
        {"repository": {"include": ["1", "2"], "exclude": ["2"]}}
    ).repository
    snapshot = provider(settings).snapshot("owner/name", repository, "main")
    assert snapshot.canonical_ids == ("1",)
    reasons = {item.id: item.reason for item in snapshot.excluded}
    assert reasons == {"3": "not in include list", "2": "explicitly excluded"}


def test_snapshot_records_unusable_refs_as_exclusions(repo_factory, tmp_path):
    """A ref that is not a commit, and one that is not a PR number, must not vanish."""
    repo = repo_factory(fixtures.build_all_compatible)
    remote = make_remote(
        tmp_path,
        repo.path,
        {
            "refs/pull/1/head": "refs/heads/pr/1",
            "refs/pull/2/head": "refs/heads/pr/2",
            "refs/pull/notice/head": "refs/heads/pr/3",
        },
    )
    tree = git(repo.path, "rev-parse", "main^{tree}").strip()
    git(remote, "update-ref", "refs/pull/9/head", tree)

    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert snapshot.canonical_ids == ("1", "2")
    reasons = {item.id: item.reason for item in snapshot.excluded}
    assert reasons["notice"].startswith("unrecognised PR ref")
    assert reasons["9"] == "unresolvable ref (not a commit)"
    assert snapshot.total_open_prs == 4


def test_zero_padded_pr_ids_collapse_and_collide(repo_factory, tmp_path):
    """``refs/pull/003/head`` names PR 3, so it must not become a second candidate."""
    repo = repo_factory(fixtures.build_all_compatible)
    remote = make_remote(
        tmp_path,
        repo.path,
        {
            "refs/pull/3/head": "refs/heads/pr/3",
            "refs/pull/003/head": "refs/heads/pr/1",
        },
    )
    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert snapshot.canonical_ids == ("3",)
    assert snapshot.prs[0].sha == repo.head("pr/3")
    reasons = {item.id: item.reason for item in snapshot.excluded}
    assert reasons["3"].startswith("duplicate PR id")


def test_snapshot_is_deterministic_across_runs(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    first = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    second = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert first.snapshot_digest() == second.snapshot_digest()
    assert [pr.to_dict() for pr in first.prs] == [pr.to_dict() for pr in second.prs]


# -- cache policy ----------------------------------------------------------------------


def test_refetch_picks_up_new_pull_refs(remote_repo, tmp_path):
    """A repeated snapshot re-fetches; it never serves a stale ref set."""
    repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    first = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert first.canonical_ids == ("1", "2", "3")

    git(remote, "fetch", "-q", str(repo.path), "refs/heads/pr/3:refs/pull/4/head")
    second = provider(settings).snapshot("owner/name", RunConfig().repository, "main")

    # Same cache repository, refreshed: the new head is present, the base is unchanged.
    assert second.repo_path == first.repo_path
    assert second.canonical_ids == ("1", "2", "3", "4")
    assert second.base_sha == first.base_sha
    assert second.by_id["4"].sha == first.by_id["3"].sha


def test_refetch_removes_pruned_refs(remote_repo, tmp_path):
    """A head withdrawn upstream is dropped from the cache, not reported as live."""
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    first = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert first.canonical_ids == ("1", "2", "3")

    git(remote, "update-ref", "-d", "refs/pull/3/head")
    second = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    assert second.canonical_ids == ("1", "2")
    assert "refs/pull/3/head" not in git(
        Path(second.repo_path), "for-each-ref", PULL_NAMESPACE
    )


def test_missing_base_is_a_provider_error(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    with pytest.raises(ProviderError, match="cannot resolve base"):
        provider(settings).snapshot("owner/name", RunConfig().repository, "release-9")


def test_unreachable_remote_is_a_provider_error(tmp_path):
    settings = GitHubConfig(
        remote=f"{tmp_path}/absent/{{owner}}/{{name}}.git",
        cache_dir=str(tmp_path / "cache"),
        api=False,
    )
    with pytest.raises(ProviderError, match="cannot fetch"):
        provider(settings).snapshot("owner/name", RunConfig().repository, "main")


# -- API metadata (fake transport; no network) -----------------------------------------


class FakeApi:
    """Stand-in for the REST transport, recording URLs and headers."""

    def __init__(self, pages: list[list[dict]], status: int = 200) -> None:
        self.pages = pages
        self.status = status
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, object]:
        self.calls.append((url, dict(headers)))
        index = min(int(_page_param(url)) - 1, len(self.pages) - 1)
        return self.status, self.pages[index]


def _page_param(url: str) -> str:
    query = url.split("?", 1)[1]
    for part in query.split("&"):
        key, _, value = part.partition("=")
        if key == "page":
            return value
    return "1"


def api_item(number: int, **fields) -> dict:
    payload = {
        "number": number,
        "title": f"Pull request {number}",
        "state": "open",
        "draft": False,
        "merged_at": None,
    }
    payload.update(fields)
    return payload


def test_api_metadata_filters_merged_closed_and_draft(remote_repo, tmp_path):
    repo, remote = remote_repo
    git(remote, "update-ref", "refs/pull/4/head", "refs/heads/pr/3")
    api = FakeApi(
        [
            [
                api_item(1),
                api_item(2, state="closed", merged_at="2026-01-01T00:00:00Z"),
                api_item(3, state="closed"),
                api_item(4, draft=True),
            ]
        ]
    )
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    provider_obj = GitHubProvider(
        settings=settings, api_transport=api, environ={TEST_TOKEN_ENV: "t0ken"}
    )
    snapshot = provider_obj.snapshot("owner/name", RunConfig().repository, "main")

    assert snapshot.canonical_ids == ("1",)
    reasons = {item.id: item.reason for item in snapshot.excluded}
    assert reasons == {"2": "merged PR", "3": "closed PR", "4": "draft"}
    assert snapshot.total_open_prs == 2  # open: 1 and 4
    assert snapshot.prs[0].title == "Pull request 1"
    assert snapshot.prs[0].draft is False
    assert snapshot.prs[0].sha == repo.head("pr/1")
    assert api.calls[0][1]["Authorization"] == "Bearer t0ken"
    assert "state=all" in api.calls[0][0]


def test_api_metadata_can_include_drafts(remote_repo, tmp_path):
    _repo, remote = remote_repo
    git(remote, "update-ref", "refs/pull/4/head", "refs/heads/pr/3")
    api = FakeApi([[api_item(1), api_item(4, draft=True)]])
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    repository = RunConfig.model_validate({"repository": {"include_drafts": True}}).repository
    snapshot = GitHubProvider(
        settings=settings, api_transport=api, environ={TEST_TOKEN_ENV: "t0ken"}
    ).snapshot("owner/name", repository, "main")
    assert snapshot.canonical_ids == ("1", "4")
    assert [pr.draft for pr in snapshot.prs] == [False, True]


def test_open_pr_without_a_head_ref_is_excluded_not_dropped(remote_repo, tmp_path):
    _repo, remote = remote_repo
    api = FakeApi([[api_item(1), api_item(2), api_item(3), api_item(7)]])
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    snapshot = GitHubProvider(
        settings=settings, api_transport=api, environ={TEST_TOKEN_ENV: "t0ken"}
    ).snapshot("owner/name", RunConfig().repository, "main")
    assert snapshot.canonical_ids == ("1", "2", "3")
    assert [(item.id, item.reason) for item in snapshot.excluded] == [
        ("7", "open PR without an advertised head ref")
    ]
    assert snapshot.total_open_prs == 4


def test_api_pagination_is_followed(remote_repo, tmp_path):
    _repo, remote = remote_repo
    api = FakeApi([[api_item(number) for number in range(1, 101)], [api_item(1), api_item(2)]])
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    provider_obj = GitHubProvider(
        settings=settings, api_transport=api, environ={TEST_TOKEN_ENV: "t0ken"}
    )
    provider_obj.snapshot("owner/name", RunConfig().repository, "main")
    assert len(api.calls) == 2
    assert "page=1" in api.calls[0][0]
    assert "page=2" in api.calls[1][0]


def test_failing_api_degrades_to_git_only(remote_repo, tmp_path):
    _repo, remote = remote_repo
    api = FakeApi([[]], status=403)
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    provider_obj = GitHubProvider(
        settings=settings, api_transport=api, environ={TEST_TOKEN_ENV: "t0ken"}
    )
    snapshot = provider_obj.snapshot("owner/name", RunConfig().repository, "main")
    assert snapshot.canonical_ids == ("1", "2", "3")
    assert any("403" in note and "Git-only" in note for note in provider_obj.notes)
    assert all(pr.draft is False for pr in snapshot.prs)


def test_git_only_snapshot_declares_its_limitation(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    provider_obj = provider(settings)
    snapshot = provider_obj.snapshot("owner/name", RunConfig().repository, "main")
    joined = " ".join(provider_obj.notes)
    assert f"no {TEST_TOKEN_ENV}" in joined
    assert "merged and closed PRs cannot be told apart" in joined
    assert "total_open_prs counts every advertised" in joined
    assert snapshot.total_open_prs == 3


def test_inspect_surfaces_provider_limitations(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    payload = inspect_repository("owner/name", "main", run_config(settings))
    assert payload["provider"] == "github"
    assert any(f"no {TEST_TOKEN_ENV}" in finding for finding in payload["findings"])
    assert [pr["id"] for pr in payload["eligible_prs"]] == ["1", "2", "3"]


# -- token handling --------------------------------------------------------------------


class LeakyApi(FakeApi):
    """Fails in a way that echoes the credential, to prove the error path redacts it."""

    def __init__(self, token: str) -> None:
        super().__init__([[]])
        self.token = token

    def __call__(self, url: str, headers: dict[str, str]) -> tuple[int, object]:
        raise OSError(f"TLS failure while sending {self.token}")


def test_token_never_reaches_the_snapshot_or_notes(remote_repo, tmp_path):
    _repo, remote = remote_repo
    token = "ghp_THISMUSTNOTAPPEAR"
    settings = remote_settings(remote, tmp_path / "cache", api=True)
    provider_obj = GitHubProvider(
        settings=settings, api_transport=LeakyApi(token), environ={TEST_TOKEN_ENV: token}
    )
    snapshot = provider_obj.snapshot("owner/name", RunConfig().repository, "main")
    assert token not in json.dumps(snapshot.to_dict())
    assert token not in " ".join(provider_obj.notes)
    assert "***" in " ".join(provider_obj.notes)
    assert snapshot.canonical_ids == ("1", "2", "3")


def test_token_in_a_remote_url_is_redacted_from_errors(tmp_path):
    """A credential embedded in the remote URL must not reach an exception message."""
    token = "ghp_URLSECRET"
    settings = GitHubConfig(
        remote=f"https://x-access-token:{token}@example.invalid/{{owner}}/{{name}}.git",
        cache_dir=str(tmp_path / "cache"),
        api=False,
        token_env=TEST_TOKEN_ENV,
    )
    with pytest.raises(ProviderError) as excinfo:
        GitHubProvider(settings=settings, environ={TEST_TOKEN_ENV: token}).snapshot(
            "owner/name", RunConfig().repository, "main"
        )
    assert token not in str(excinfo.value)
    assert "***@" in str(excinfo.value)


def test_locator_with_embedded_credential_is_redacted_and_rejected():
    """A rejected locator is quoted back, so its userinfo must be stripped first."""
    token = "ghp_LOCATORSECRET"
    with pytest.raises(ProviderError) as excinfo:
        GitHubProvider().resolve(f"https://x-access-token:{token}@gitlab.example.com/o/n")
    message = str(excinfo.value)
    assert token not in message
    assert "***@" in message


def test_token_never_reaches_the_report(remote_repo, tmp_path, monkeypatch):
    """A token in the environment must not be serialised anywhere in a run's output."""
    _repo, remote = remote_repo
    token = "ghp_REPORTMUSTNOTCONTAINME"
    monkeypatch.setenv(TEST_TOKEN_ENV, token)
    settings = remote_settings(remote, tmp_path / "cache", api=False)
    output = tmp_path / "out"
    report, _ = run_optimize(
        repo_path="owner/name",
        base_ref="main",
        config=run_config(settings),
        config_path=None,
        output_dir=output,
    )
    assert token not in json.dumps(report)
    leaked = [
        str(path.relative_to(tmp_path))
        for path in tmp_path.rglob("*")
        if path.is_file() and token.encode() in path.read_bytes()
    ]
    assert leaked == []
    # The cache's remote URL is the configured template, with no credential spliced in.
    for url in git(Path(report["repository"]["path"]), "config", "--get-all", "remote.origin.url"):
        assert token not in url


def test_token_is_not_required(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    snapshot = provider(settings, environ={"PATH": "/usr/bin"}).snapshot(
        "owner/name", RunConfig().repository, "main"
    )
    assert snapshot.canonical_ids == ("1", "2", "3")


# -- end to end through the seam -------------------------------------------------------


def test_optimize_through_github_provider_matches_the_local_provider(remote_repo, tmp_path):
    """The payoff of the seam: identical commits give an identical selection."""
    repo, remote = remote_repo

    local_report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=RunConfig.model_validate(
            {
                "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
                "optimization": {"workers": 1, "max_evaluations": 40},
            }
        ),
        config_path=None,
        output_dir=tmp_path / "local",
    )

    settings = remote_settings(remote, tmp_path / "cache")
    github_report, _ = run_optimize(
        repo_path="owner/name",
        base_ref="main",
        config=run_config(settings),
        config_path=None,
        output_dir=tmp_path / "github",
    )

    assert github_report["repository"]["provider"] == "github"
    assert github_report["snapshot"]["eligible_prs"] == local_report["snapshot"]["eligible_prs"]
    assert github_report["selected_prs"] == local_report["selected_prs"]
    assert github_report["search"]["status"] == local_report["search"]["status"]
    assert github_report["release_candidate"]["verified"] is True

    stored = json.loads((tmp_path / "github" / "report.json").read_text(encoding="utf-8"))
    assert stored["repository"]["provider"] == "github"
    assert stored["snapshot"]["digest"] == github_report["snapshot"]["digest"]


def test_optimize_report_keeps_the_git_only_caveat(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    report, _ = run_optimize(
        repo_path="owner/name",
        base_ref="main",
        config=run_config(settings),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert any(f"no {TEST_TOKEN_ENV}" in note for note in report["search"]["notes"])
    assert f"no {TEST_TOKEN_ENV}" in (tmp_path / "out" / "report.md").read_text(encoding="utf-8")


def test_snapshot_roundtrips_through_serialisation(remote_repo, tmp_path):
    _repo, remote = remote_repo
    settings = remote_settings(remote, tmp_path / "cache")
    original = provider(settings).snapshot("owner/name", RunConfig().repository, "main")
    restored = Snapshot.from_dict(json.loads(json.dumps(original.to_dict())))
    assert restored.snapshot_digest() == original.snapshot_digest()
    assert restored.canonical_ids == original.canonical_ids


# -- live GitHub (opt-in) --------------------------------------------------------------


@pytest.mark.network
@pytest.mark.skipif(
    not os.environ.get("RCO_NETWORK"),
    reason="live GitHub path; set RCO_NETWORK=1 to run it",
)
def test_live_github_repository(tmp_path):
    """Anonymous HTTPS against a real repository; skipped unless explicitly requested."""
    settings = GitHubConfig(cache_dir=str(tmp_path / "cache"), api=False)
    provider_obj = GitHubProvider(settings=settings, environ={})
    snapshot = provider_obj.snapshot(
        provider_obj.resolve("https://github.com/pallets/itsdangerous"),
        RunConfig().repository,
        "main",
    )
    assert snapshot.base_sha
    assert snapshot.prs
    for pr in snapshot.prs:
        git(Path(snapshot.repo_path), "cat-file", "-e", f"{pr.sha}^{{commit}}")
