from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from rco import git_ops
from rco.config import GitLabConfig, RepositoryConfig, RunConfig
from rco.errors import ProviderError
from rco.providers import select_provider
from rco.providers.gitlab import GitLabProvider
from tests import fixtures


@pytest.fixture
def gitlab(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    remote = tmp_path / 'group' / 'nested' / 'repo.git'
    remote.parent.mkdir(parents=True)
    git_ops.run_git(['clone', '--bare', str(repo.path), str(remote)], tmp_path)
    rows = []
    for i in range(1, 4):
        sha = repo.head(f'pr/{i}')
        git_ops.run_git(['update-ref', f'refs/merge-requests/{i}/head', sha], remote)
        rows.append(dict(iid=i, sha=sha, state='opened', target_branch='main',
                         draft=i == 3, title=f'MR {i}'))
    settings = GitLabConfig(remote=str(tmp_path / '{project}.git'),
                            cache_dir=str(tmp_path / 'cache'))
    def api(url, headers):
        assert '/group%2Fnested%2Frepo/merge_requests?' in url
        assert parse_qs(urlsplit(url).query)['target_branch'] == ['main']
        return 200, rows
    return GitLabProvider(settings=settings, api_transport=api, environ={}), rows, repo, remote


def test_pinned_heads_and_draft_filter(gitlab):
    provider, rows, repo, _ = gitlab
    snapshot = provider.snapshot('group/nested/repo', RepositoryConfig(), None)
    assert snapshot.canonical_ids == ('1', '2')
    assert snapshot.total_open_prs == 3
    assert snapshot.excluded[0].reason == 'draft'
    assert snapshot.base_sha == repo.head()
    for pr in snapshot.prs:
        assert pr.sha == rows[int(pr.id)-1]['sha']
        assert git_ops.resolve_commit(Path(snapshot.repo_path), pr.sha) == pr.sha
    assert snapshot.prs[0].changed_files


def test_ref_movement_fails_closed(gitlab):
    provider, rows, repo, remote = gitlab
    git_ops.run_git(['update-ref', 'refs/merge-requests/1/head', repo.head()], remote)
    with pytest.raises(ProviderError, match='changed during fetch'):
        provider.snapshot('group/nested/repo', RepositoryConfig(), None)


def test_api_failure_no_git_only_fallback(gitlab):
    provider, *_ = gitlab
    provider.api = lambda *_: (403, {})
    with pytest.raises(ProviderError, match='no partial snapshot'):
        provider.snapshot('group/nested/repo', RepositoryConfig(), None)


def test_include_and_exclude(gitlab):
    provider, *_ = gitlab
    result = provider.snapshot('group/nested/repo', RepositoryConfig(
        include=['2', '3'], exclude=['2'], include_drafts=True), None)
    assert result.canonical_ids == ('3',)


def test_resolve_and_select():
    provider = select_provider(RunConfig(repository={'provider': 'gitlab', 'gitlab': {
        'instance': 'https://git.example.org/gitlab'}}))
    assert provider.resolve('https://git.example.org/gitlab/a/b/c.git') == 'a/b/c'
    for url in ('https://gitlab.com/a/b', 'a/../b', 'a/b/-/merge_requests/1',
                'https://token@git.example.org/gitlab/a/b'):
        with pytest.raises(ProviderError):
            provider.resolve(url)


def test_pagination_never_accepts_truncated_population(gitlab, monkeypatch):
    from rco.providers import gitlab as module
    provider, rows, *_ = gitlab
    monkeypatch.setattr(module, 'MAX_PAGES', 1)
    provider.api = lambda *_: (200, [dict(rows[0], iid=i) for i in range(1, 101)])
    with pytest.raises(ProviderError, match='pagination cap'):
        provider.snapshot('group/nested/repo', RepositoryConfig(), None)


def test_old_snapshot_survives_new_fetch(gitlab):
    provider, rows, repo, remote = gitlab
    first = provider.snapshot('group/nested/repo', RepositoryConfig(), None)
    new_sha = repo.head('pr/3')
    rows[0]['sha'] = new_sha
    git_ops.run_git(['update-ref', 'refs/merge-requests/1/head', new_sha], remote)
    second = provider.snapshot('group/nested/repo', RepositoryConfig(), None)
    assert first.repo_path != second.repo_path
    assert first.prs[0].sha != second.prs[0].sha
    assert git_ops.resolve_commit(first.repo_path, 'refs/rco/mr/1') == first.prs[0].sha


def test_no_token_in_remote_or_fetch_arguments(gitlab):
    provider, *_ = gitlab
    provider.environ = {'GITLAB_TOKEN': 'fake-sensitive-token'}
    assert provider._headers()['PRIVATE-TOKEN'] == 'fake-sensitive-token'
    assert 'fake-sensitive-token' not in repr(provider._git_env())
    assert provider.settings.instance == 'https://gitlab.com'


def test_optimization_through_gitlab_provider(gitlab, monkeypatch, tmp_path):
    from rco.providers import gitlab as module
    from rco.runner import run_optimize

    provider, _, _, _ = gitlab
    monkeypatch.setattr(module, 'api_get', provider.api)
    config = RunConfig.model_validate({
        'repository': {'provider': 'gitlab', 'gitlab': provider.settings.model_dump()},
        'verification': {'backend': 'local', 'allow_untrusted_local': True,
                         'test': ['test -f pyproject.toml']},
        'optimization': {'mode': 'exact', 'max_evaluations': 10, 'workers': 1}})
    report, _ = run_optimize(repo_path='group/nested/repo', base_ref='main',
                             config=config, config_path=None, output_dir=tmp_path / 'optimize')
    assert report['repository']['provider'] == 'gitlab'
    assert report['selected_count'] == 2
    assert report['release_candidate']['verified'] is True
