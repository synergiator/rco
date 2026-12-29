import json

import pytest

from rco.benchmarks.oss_replay import run_oss_replay, validate_oss_replay_manifest
from rco.config import RunConfig
from rco.gitlab_replay import manifest_for
from rco.gitlab_train import TrainCar
from rco.providers.local import LocalProvider
from tests import fixtures


def test_frozen_queue_beats_fifo_with_reordering(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_order_dependent)
    config = RunConfig.model_validate({
        'repository': {'provider': 'gitlab'},
        'verification': {'policy': 'incremental', 'allow_untrusted_local': True,
                         'test': ['PYTHONPATH=src python -c "import importlib.util; '
                                  's=importlib.util.find_spec(\'pkg.consumer\'); '
                                  's and __import__(\'pkg.consumer\')"']},
        'optimization': {'ordering': 'permutation', 'max_evaluations': 12}})
    snapshot = LocalProvider().snapshot(str(repo.path), config.repository, None)
    train = (TrainCar(1, '2', 'failed', None), TrainCar(2, '1', 'pending', None))
    manifest = manifest_for(train, snapshot, config)
    # Sorted JSON serialisation must not reverse the observed order.
    manifest = json.loads(json.dumps(manifest, sort_keys=True))
    assert list(validate_oss_replay_manifest(manifest)['pr_heads']) == ['2', '1']
    manifest['algorithms'] = ['fifo', 'exhaustive']
    report = run_oss_replay(manifest, output_dir=tmp_path / 'replay')
    rows = {r['algorithm']: r for r in report['results']}
    assert rows['fifo']['selected_ids'] == ['1']
    assert rows['exhaustive']['selected_ids'] == ['1', '2']
    assert report['provenance']['queue_order'] == ['2', '1']
    assert report['oracle_optimum'] is None
    manifest['queue_order'] = ['1', '1']
    with pytest.raises(ValueError, match='queue_order'):
        validate_oss_replay_manifest(manifest)
