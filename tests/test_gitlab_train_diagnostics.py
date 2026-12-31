import pytest

from rco.config import RepositoryConfig
from rco.errors import ProviderError
from rco.gitlab_train import TrainCar, read_train, scope_config
from rco.providers.gitlab import GitLabProvider


def _row(car_id, iid, *, status=None, pipeline_status='success', base='main',
         mr_state='opened'):
    row = dict(id=car_id, target_branch=base, merge_request=dict(iid=iid, state=mr_state),
               pipeline=dict(status=pipeline_status, sha='a' * 40))
    if status is not None:
        row['status'] = status
    return row


def _provider(list_handler, project_handler=None):
    calls = []

    def transport(url, headers):
        calls.append(url)
        if '/merge_trains/' in url:
            return list_handler(url)
        if '/merge_requests' in url:
            return 404, None
        if '/api/v4/projects/' in url:
            if project_handler is None:
                return 404, None
            return project_handler(url)
        return 404, None

    return GitLabProvider(api_transport=transport, environ={}), calls


def test_read_train_surfaces_car_train_status_separately_from_pipeline_status():
    rows = [_row(10, 1, status='stale', pipeline_status='failed'),
            _row(20, 2, status='fresh')]
    provider, _ = _provider(lambda url: (200, rows))
    train = read_train(provider, 'group/repo', 'main')
    assert train[0].status == 'stale'
    assert train[0].pipeline_status == 'failed'
    assert train[1].status == 'fresh'


def test_train_car_status_defaults_to_none_for_existing_constructors():
    car = TrainCar(1, '3', 'success', None)
    assert car.status is None


def test_read_train_rejects_non_string_car_status():
    provider, _ = _provider(lambda url: (200, [_row(10, 1, status=5)]))
    with pytest.raises(ProviderError, match='invalid'):
        read_train(provider, 'group/repo', 'main')


def test_empty_train_with_merge_trains_disabled_is_not_an_empty_train():
    provider, calls = _provider(lambda url: (200, []),
                                lambda url: (200, {'id': 1, 'merge_trains_enabled': False}))
    with pytest.raises(ProviderError, match='not enabled'):
        read_train(provider, 'group/repo', 'main')
    assert any(url.endswith('/api/v4/projects/group%2Frepo') for url in calls)


def test_empty_train_with_project_setting_absent_is_not_enabled():
    provider, _ = _provider(lambda url: (200, []), lambda url: (200, {'id': 1}))
    with pytest.raises(ProviderError, match='not enabled'):
        read_train(provider, 'group/repo', 'main')


def test_empty_train_with_merge_trains_enabled_stays_empty_and_scope_fails_closed():
    provider, _ = _provider(lambda url: (200, []),
                            lambda url: (200, {'id': 1, 'merge_trains_enabled': True}))
    train = read_train(provider, 'group/repo', 'main')
    assert train == ()
    with pytest.raises(ProviderError, match='no active'):
        scope_config(RepositoryConfig(), train)


def test_empty_train_with_failing_project_probe_stays_empty():
    provider, _ = _provider(lambda url: (200, []), lambda url: (403, {'message': 'no'}))
    assert read_train(provider, 'group/repo', 'main') == ()


def test_pagination_still_reads_every_page_without_probing_project_settings():
    first = [_row(iid, iid, status='fresh') for iid in range(1, 101)]

    def list_handler(url):
        return (200, first) if url.endswith('&page=1') else (200, [_row(101, 101, status='idle')])

    provider, calls = _provider(list_handler)
    train = read_train(provider, 'group/repo', 'main')
    assert len(train) == 101
    assert train[-1].iid == '101'
    assert not any(url.endswith('/api/v4/projects/group%2Frepo') for url in calls)
