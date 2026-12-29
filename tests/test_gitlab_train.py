import pytest

from rco.config import RepositoryConfig
from rco.errors import ProviderError
from rco.gitlab_train import TrainCar, compare, read_train, scope_config
from rco.providers.gitlab import GitLabProvider
from rco.providers.local import LocalProvider
from tests import fixtures


def test_read_train_orders_by_car_id_not_mr_iid():
    rows = [dict(id=20, target_branch='main', merge_request=dict(iid=1, state='opened'),
                 pipeline=dict(status='failed', sha='a'*40)),
            dict(id=10, target_branch='main', merge_request=dict(iid=9, state='opened'),
                 pipeline=None)]
    def transport(url, headers):
        assert '/merge_trains/main?' in url
        assert 'scope=active' in url
        return 200, rows
    provider = GitLabProvider(api_transport=transport, environ={})
    train = read_train(provider, 'group/repo', 'main')
    assert [c.iid for c in train] == ['9', '1']
    assert train[1].pipeline_status == 'failed'
    assert scope_config(RepositoryConfig(include=['1']), train).include == ['1']
    with pytest.raises(ProviderError, match='no active'):
        scope_config(RepositoryConfig(exclude=['9', '1']), train)
    provider.api = lambda *_: (403, {})
    with pytest.raises(ProviderError, match='not an empty train'):
        read_train(provider, 'group/repo', 'main')


def test_report_advice_rejects_stale_and_does_not_assign_blame(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = LocalProvider().snapshot(str(repo.path), RepositoryConfig(), None)
    train = (TrainCar(1, '3', 'success', None), TrainCar(2, '1', 'failed', None),
             TrainCar(3, '2', 'pending', None))
    report = {'repository': {'provider': 'gitlab', 'identity': snapshot.repo_identity,
                             'base_ref': 'main', 'base_sha': snapshot.base_sha},
              'snapshot': {'digest': snapshot.snapshot_digest()}, 'verification_result': 'PASS',
              'merge_order': ['1', '3'], 'policies': {'verification': 'final'},
              'release_candidate': {'verified': True, 'fresh_verification': True,
                                    'merge_order': ['1', '3']}}
    advice = compare(train, snapshot, report)
    assert advice['verified_candidate_order'] == ['1', '3']
    assert advice['changes_relative_order']
    assert advice['failed_pipeline_prefixes'] == [['3', '1']]
    assert advice['deferred_not_proven_incompatible'] == ['2']
    assert not advice['merge_authorization']
    assert not advice['incremental_gates_declared']
    report['snapshot']['digest'] = 'stale'
    with pytest.raises(ValueError, match='stale'):
        compare(train, snapshot, report)
