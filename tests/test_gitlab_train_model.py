import json

import pytest

from rco import git_ops
from rco.benchmarks.oss_replay import run_oss_replay
from rco.config import RepositoryConfig, RunConfig
from rco.errors import ProviderError
from rco.gitlab_replay import manifest_for
from rco.gitlab_train import compare, read_train, scope_config
from rco.runner import run_optimize
from tests import fixtures
from tests.gitlab_train_model import FakeCar, FakeMergeTrain

GATE = ('PYTHONPATH=src python -c "import importlib.util; '
        "s=importlib.util.find_spec('pkg.consumer'); "
        "s is None or bool(__import__('pkg.consumer'))\"")


def _model(repo_factory, tmp_path, *, iids, **kwargs):
    repo = repo_factory(fixtures.build_order_dependent, name=f'repo-{tmp_path.name}')
    model = FakeMergeTrain.create(repo.path, tmp_path, iids=iids, **kwargs)
    return model, repo


def _run_config(tmp_path, *, ordering='permutation', budget=20):
    return RunConfig.model_validate({
        'repository': {'provider': 'gitlab', 'gitlab': {
            'remote': str(tmp_path / '{project}.git'),
            'cache_dir': str(tmp_path / 'cache')}},
        'verification': {'backend': 'local', 'policy': 'incremental',
                         'allow_untrusted_local': True, 'test': [GATE]},
        'optimization': {'ordering': ordering, 'max_evaluations': budget, 'workers': 1}})


# -- read_train over the fake API -----------------------------------------------------------


def test_read_train_reads_cars_sorted_by_car_id_and_paginates(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    car2 = model.add('2')
    car1 = model.add('1')
    assert car1.id > car2.id
    train = read_train(model.provider(tmp_path), model.project, 'main')
    assert [c.iid for c in train] == ['2', '1']
    assert train[0].id < train[1].id
    assert all(c.status == 'fresh' for c in train)
    assert all(c.pipeline_status is None for c in train)

    pages = []

    def paged(url, headers):
        pages.append(url)
        if url.endswith('&page=1'):
            rows = [car.row('main') for car in model.cars]
            rows += [FakeCar(1000 + i, str(1000 + i), 'a' * 40).row('main')
                     for i in range(1, 100)]
            return 200, rows
        return 200, []

    provider = model.provider(tmp_path)
    provider.api = paged
    assert len(read_train(provider, model.project, 'main')) == 101
    assert len(pages) == 2 and 'page=2' in pages[1]


def test_read_train_refuses_api_error_and_duplicate_cars(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    model.add('2')
    model.add('1')
    provider = model.provider(tmp_path)
    model.list_status = 500
    with pytest.raises(ProviderError, match='unavailable'):
        read_train(provider, model.project, 'main')
    model.list_status = 200

    def dupes(url, headers):
        if url.endswith('&page=1'):
            return 200, [car.row('main') for car in model.cars] * 100
        return 200, [model.cars[0].row('main')]

    provider.api = dupes
    with pytest.raises(ProviderError, match='duplicate'):
        read_train(provider, model.project, 'main')


def test_read_train_refuses_wrong_branch_and_non_opened(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    model.add('2')
    provider = model.provider(tmp_path)
    row = model.cars[0].row('main')
    model.list_payload = [{**row, 'target_branch': 'other'}]
    with pytest.raises(ProviderError, match='invalid'):
        read_train(provider, model.project, 'main')
    model.list_payload = [{**row, 'merge_request': {**row['merge_request'], 'state': 'merged'}}]
    with pytest.raises(ProviderError, match='invalid'):
        read_train(provider, model.project, 'main')
    model.list_payload = [{**row, 'pipeline': None}]
    assert read_train(provider, model.project, 'main')[0].pipeline_status is None


# -- free tier vs paid empty train ---------------------------------------------------------


def test_free_tier_empty_list_is_reported_as_not_enabled(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'], merge_trains_enabled=False)
    with pytest.raises(ProviderError, match='not enabled'):
        read_train(model.provider(tmp_path), model.project, 'main')


def test_paid_empty_list_reads_empty_and_scope_fails_closed(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'], merge_trains_enabled=True)
    provider = model.provider(tmp_path)
    assert read_train(provider, model.project, 'main') == ()
    with pytest.raises(ProviderError, match='no active'):
        scope_config(RepositoryConfig(), ())


# -- stateful pipelines: real merges and gates ---------------------------------------------


def test_fail_and_restart_order_comes_from_real_merges_and_gates(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path / 'backward', iids=['2', '1'])
    model.add('2')
    model.add('1')
    workdir = tmp_path / 'work'
    workdir.mkdir()
    model.run(workdir)
    # [2, 1]: MR 2 alone fails the gate, is dropped, MR 1 restarts with a new car id.
    assert [f['iid'] for f in model.failures] == ['2']
    assert [(c.iid, c.pipeline_status) for c in sorted(model.cars, key=lambda c: c.id)] == [
        ('1', 'success')]
    assert all(c.id > 101 for c in model.cars)
    assert model.cars[0].pipeline_sha

    passing, _ = _model(repo_factory, tmp_path / 'forward', iids=['2', '1'])
    passing.add('1')
    passing.add('2')
    workdir2 = tmp_path / 'work2'
    workdir2.mkdir()
    passing.run(workdir2)
    assert passing.failures == []
    assert [c.pipeline_status for c in sorted(passing.cars, key=lambda c: c.id)] == [
        'success', 'success']


def test_refresh_marks_cars_stale_and_compare_surfaces_them(repo_factory, tmp_path,
                                                            monkeypatch):
    from rco.providers import gitlab as module

    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    monkeypatch.setattr(module, 'api_get', model.api_transport)
    model.add('1')
    model.add('2')
    model.run(tmp_path / 'work')
    model.refresh(base_moved=True)
    stale = read_train(model.provider(tmp_path), model.project, 'main')
    assert [c.status for c in stale] == ['stale', 'stale']
    provider = model.provider(tmp_path)
    config = RunConfig.model_validate({
        'repository': {'provider': 'gitlab', 'gitlab': provider.settings.model_dump()},
        'verification': {'backend': 'local', 'allow_untrusted_local': True,
                         'test': [GATE]},
        'optimization': {'ordering': 'permutation', 'max_evaluations': 20, 'workers': 1}})
    snapshot = provider.snapshot(model.project, scope_config(config.repository, stale),
                                 'main')
    report, _ = run_optimize(repo_path=model.project, base_ref='main', config=config,
                             config_path=None, output_dir=tmp_path / 'opt')
    advice = compare(stale, snapshot, report)
    assert advice['merge_authorization'] is False
    assert advice['observed_train'][0]['status'] == 'stale'


def test_exclude_scope_retained_and_snapshot_reports_stale(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    model.add('2')
    model.add('1')
    train = read_train(model.provider(tmp_path), model.project, 'main')
    scoped = scope_config(RepositoryConfig(include=['1'], exclude=['2']), train)
    assert scoped.include == ['1']
    with pytest.raises(ProviderError, match='no active'):
        scope_config(RepositoryConfig(include=['1'], exclude=['1']), train)


# -- end to end: provider snapshot -> optimize -> compare ----------------------------------


def test_gitlab_provider_snapshot_optimize_compare_end_to_end(repo_factory, tmp_path,
                                                              monkeypatch):
    from rco.providers import gitlab as module

    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    monkeypatch.setattr(module, 'api_get', model.api_transport)
    model.add('1')
    model.add('2')
    provider = model.provider(tmp_path)
    config = RunConfig.model_validate({
        'repository': {'provider': 'gitlab', 'gitlab': provider.settings.model_dump()},
        'verification': {'backend': 'local', 'policy': 'incremental',
                         'allow_untrusted_local': True, 'test': [GATE]},
        'optimization': {'ordering': 'permutation', 'max_evaluations': 20, 'workers': 1}})
    train = read_train(provider, model.project, 'main')
    snapshot = provider.snapshot(model.project, scope_config(config.repository, train),
                                 'main')
    report, _ = run_optimize(repo_path=model.project, base_ref='main', config=config,
                             config_path=None, output_dir=tmp_path / 'opt')
    assert report['repository']['provider'] == 'gitlab'
    assert report['verification_result'] == 'PASS'
    after = read_train(provider, model.project, 'main')
    advice = compare(after, snapshot, report)
    assert advice['merge_authorization'] is False
    assert advice['verified_candidate_order'] == ['1', '2']
    assert advice['failed_pipeline_prefixes'] == []
    assert advice['current_order'] == ['1', '2']


# -- replay ---------------------------------------------------------------------------------


def test_replay_from_observed_queue_has_queue_order_and_no_oracle(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    model.add('2')
    model.add('1')
    config = _run_config(tmp_path, ordering='permutation', budget=12)
    provider = GitLabProviderForReplay(model, tmp_path)
    train = read_train(provider, model.project, 'main')
    snapshot = provider.snapshot(model.project, scope_config(config.repository, train),
                                 'main')
    assert snapshot.canonical_ids == ('1', '2')
    manifest = manifest_for(train, snapshot, config)
    manifest = json.loads(json.dumps(manifest, sort_keys=True))
    assert manifest['queue_order'] == ['2', '1']
    manifest['algorithms'] = ['fifo', 'exhaustive']
    report = run_oss_replay(manifest, output_dir=tmp_path / 'replay')
    rows = {row['algorithm']: row for row in report['results']}
    assert report['oracle_optimum'] is None
    assert report['provenance']['queue_order'] == ['2', '1']
    assert rows['fifo']['selected_ids'] == ['1']
    assert rows['exhaustive']['selected_ids'] == ['1', '2']


class GitLabProviderForReplay:
    """A provider whose git remote is served by the fake model's bare repo."""

    def __init__(self, model, tmp_path):
        from rco.config import GitLabConfig
        from rco.providers.gitlab import GitLabProvider

        self._provider = GitLabProvider(
            settings=GitLabConfig(instance='https://gitlab.com',
                                  remote=str(tmp_path / '{project}.git'),
                                  cache_dir=str(tmp_path / 'cache')),
            api_transport=model.api_transport, environ={})

    def __getattr__(self, name):
        return getattr(self._provider, name)


def test_fake_transport_is_read_only_and_fails_closed(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    assert model.api_transport('/api/v4/projects/group%2Frepo/unknown', {}) == (404, None)
    assert model.api_transport('/not-api', {}) == (404, None)
    assert model.list_status == 200


def test_fake_remote_exposes_merge_request_refs(repo_factory, tmp_path):
    model, _ = _model(repo_factory, tmp_path, iids=['2', '1'])
    for iid in ('1', '2'):
        assert git_ops.resolve_commit(
            model.remote, f'refs/merge-requests/{iid}/head') == model.head_shas[iid]
