"""Freeze an observed merge train as inputs for the existing offline replay adapter."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rco.config import RunConfig, load_config
from rco.errors import ProviderError
from rco.gitlab_train import TrainCar, read_train, scope_config
from rco.models import Snapshot
from rco.providers.gitlab import GitLabProvider


def manifest_for(train: tuple[TrainCar, ...], snapshot: Snapshot,
                 config: RunConfig) -> dict[str, Any]:
    queue = [car.iid for car in train]
    if not queue or set(queue) != set(snapshot.canonical_ids) or len(queue) != len(set(queue)):
        raise ValueError('replay requires every observed train car to be eligible and pinned')
    v = config.verification
    if not v.has_gates or v.env or v.attempts != 1 or v.timeout_seconds != 600:
        raise ValueError('replay adapter requires gates, one attempt, default timeout and no env')
    if config.resources != type(config.resources)() or config.optimization.relations:
        raise ValueError('replay adapter cannot preserve custom resources or relations')
    if config.optimization.ordering.value not in ('canonical', 'permutation'):
        raise ValueError('replay adapter supports canonical or permutation ordering')
    if not config.optimization.max_evaluations:
        raise ValueError('replay requires an explicit evaluation budget')
    if v.backend.value == 'local' and not v.allow_untrusted_local:
        raise ValueError('local replay requires explicit trust in candidate code')
    # The existing adapter currently fixes the per-subset permutation limit at its default.
    if config.optimization.max_permutations_per_subset != 8:
        raise ValueError('replay adapter requires default per-subset permutation limit')
    return {'version': 1, 'adapter': 'oss-replay', 'offline': True,
            'name': 'gitlab-train-observation', 'repository': snapshot.repo_path,
            'base_sha': snapshot.base_sha,
            'pr_heads': {iid: snapshot.by_id[iid].sha for iid in queue}, 'queue_order': queue,
            'verification': {'backend': v.backend.value, 'policy': v.policy.value,
                             'trusted_local': v.allow_untrusted_local, 'setup': v.setup,
                             'build': v.build, 'test': v.test, 'image': v.image,
                             'image_digest': v.image_digest},
            'ordering': config.optimization.ordering.value,
            'seed': config.optimization.seed, 'budget': config.optimization.max_evaluations,
            'algorithms': ['fifo', 'adaptive'],
            'observation': {'provider': 'gitlab', 'repository': snapshot.repo_identity,
                            'snapshot_digest': snapshot.snapshot_digest(),
                            'train_pipeline_status_is_not_oracle': True}}


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    if config.repository.provider != 'gitlab':
        raise ValueError('GitLab provider required')
    provider = GitLabProvider(settings=config.repository.gitlab)
    base = config.repository.base
    train = read_train(provider, args.repo, base)
    snapshot = provider.snapshot(args.repo, scope_config(config.repository, train), base)
    after = read_train(provider, args.repo, base)
    if [(c.id, c.iid) for c in train] != [(c.id, c.iid) for c in after]:
        raise ProviderError('train membership changed during capture; retry')
    manifest = manifest_for(train, snapshot, config)
    from rco.benchmarks.oss_replay import validate_oss_replay_manifest

    validate_oss_replay_manifest(manifest)
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(manifest, stream, indent=2, sort_keys=True)
        stream.write('\n')
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except (ValueError, RuntimeError, OSError, TypeError, KeyError) as exc:
        print(f'rco GitLab replay: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
