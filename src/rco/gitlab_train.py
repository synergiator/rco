"""Read-only merge train planning and comparison with an immutable RCO report."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from rco.config import RepositoryConfig, load_config
from rco.errors import ProviderError
from rco.models import Snapshot
from rco.providers.gitlab import MAX_PAGES, GitLabProvider


@dataclass(frozen=True)
class TrainCar:
    id: int
    iid: str
    pipeline_status: str | None
    pipeline_sha: str | None
    status: str | None = None


def _merge_trains_enabled(provider: GitLabProvider, project: str) -> bool | None:
    """Probe the project setting; None when the probe itself is inconclusive."""
    url = f'{provider.settings.instance}/api/v4/projects/{quote(project, safe="")}'
    status, payload = provider.api(url, provider._headers())
    if status != 200 or not isinstance(payload, dict):
        return None
    return payload.get('merge_trains_enabled') is True


def read_train(provider: GitLabProvider, project: str, base: str) -> tuple[TrainCar, ...]:
    project = provider.resolve(project)
    endpoint = (f'{provider.settings.instance}/api/v4/projects/{quote(project, safe="")}'
                f'/merge_trains/{quote(base, safe="")}')
    cars = []
    for page in range(1, MAX_PAGES + 1):
        query = urlencode(dict(scope='active', sort='asc', per_page=100, page=page))
        status, rows = provider.api(f'{endpoint}?{query}', provider._headers())
        if status != 200 or not isinstance(rows, list):
            raise ProviderError(f'GitLab merge train unavailable (HTTP {status}); '
                                'check tier and permissions, not an empty train')
        for row in rows:
            if not isinstance(row, dict):
                raise ProviderError('invalid merge train response')
            mr, pipeline = row.get('merge_request'), row.get('pipeline') or {}
            train_status = row.get('status')
            if (not isinstance(mr, dict) or type(mr.get('iid')) is not int
                    or mr['iid'] <= 0 or type(row.get('id')) is not int or row['id'] <= 0
                    or row.get('target_branch') != base or mr.get('state') != 'opened'
                    or not isinstance(pipeline, dict)
                    or (train_status is not None and not isinstance(train_status, str))):
                raise ProviderError('invalid or changing merge train response; retry')
            cars.append(TrainCar(row['id'], str(mr['iid']), pipeline.get('status'),
                                 pipeline.get('sha'), train_status))
        if len(rows) < 100:
            if (len({car.id for car in cars}) != len(cars)
                    or len({car.iid for car in cars}) != len(cars)):
                raise ProviderError('duplicate merge train entries; retry')
            if not cars and _merge_trains_enabled(provider, project) is False:
                raise ProviderError(
                    'merge trains are not enabled for this project '
                    '(Premium tier or Maintainer role), not an empty train')
            return tuple(sorted(cars, key=lambda car: car.id))
    raise ProviderError('merge train pagination cap reached')


def scope_config(config: RepositoryConfig, train: tuple[TrainCar, ...]) -> RepositoryConfig:
    """Retain operator filters; an empty include must never mean 'all open MRs'."""
    ids = [car.iid for car in train if (not config.include or car.iid in config.include)
           and car.iid not in config.exclude]
    if not ids:
        raise ProviderError('no active train MRs within configured scope')
    return config.model_copy(update={'include': ids})


def compare(train: tuple[TrainCar, ...], current: Snapshot, report: dict[str, Any]) -> dict:
    """Recommend only a still-current, freshly verified, train-scoped RC."""
    repository = report.get('repository') or {}
    rc = report.get('release_candidate') or {}
    if (repository.get('provider') != 'gitlab'
            or repository.get('identity') != current.repo_identity
            or repository.get('base_ref') != current.base_ref
            or repository.get('base_sha') != current.base_sha
            or report.get('snapshot', {}).get('digest') != current.snapshot_digest()):
        raise ValueError('stale or different report snapshot; rerun optimization')
    if (rc.get('verified') is not True or rc.get('fresh_verification') is not True
            or report.get('verification_result') != 'PASS'):
        raise ValueError('no fresh verified release candidate')
    order = rc.get('merge_order')
    queued = [car.iid for car in train]
    if (not isinstance(order, list) or not order or any(not isinstance(i, str) for i in order)
            or len(set(order)) != len(order) or order != report.get('merge_order')
            or not set(order) <= set(current.canonical_ids) <= set(queued)):
        raise ValueError('candidate/report scope is not a subset of the current train')
    deferred = [iid for iid in queued if iid not in order]
    incremental = report.get('policies', {}).get('verification') == 'incremental'
    return {'schema': 1, 'kind': 'read-only-merge-train-advice',
            'repository': current.repo_identity, 'base_sha': current.base_sha,
            'snapshot_digest': current.snapshot_digest(),
            'observed_train': [asdict(car) for car in train], 'current_order': queued,
            'verified_candidate_order': order, 'deferred_not_proven_incompatible': deferred,
            'eligible_but_not_selected': [i for i in deferred if i in current.by_id],
            'outside_eligible_scope': [i for i in deferred if i not in current.by_id],
            'changes_relative_order': order != [i for i in queued if i in order],
            'incremental_gates_declared': incremental,
            'failed_pipeline_prefixes': [queued[:idx+1] for idx, car in enumerate(train)
                                        if car.pipeline_status == 'failed'],
            'merge_authorization': False,
            'limitations': ['Failed cumulative pipelines do not identify a faulty MR.',
                            'GitLab dependencies, approvals and merge strategy are authoritative.',
                            'Snapshot comparisons are observations, not transactional locks.',
                            'Final-policy verification alone does not certify every train prefix.']}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--base')
    parser.add_argument('--report', type=Path,
                        help='compare existing report; otherwise emit a scope plan')
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if config.repository.provider != 'gitlab':
            raise ValueError('GitLab provider required')
        provider = GitLabProvider(settings=config.repository.gitlab)
        base = args.base or config.repository.base
        train = read_train(provider, args.repo, base)
        scoped = scope_config(config.repository, train)
        if args.report:
            snapshot = provider.snapshot(args.repo, scoped, base)
            after = read_train(provider, args.repo, base)
            if [(c.id, c.iid) for c in train] != [(c.id, c.iid) for c in after]:
                raise ValueError('train membership/order changed during snapshot; retry')
            payload = compare(after, snapshot, json.loads(args.report.read_text()))
        else:
            payload = {'kind': 'train-scope-plan', 'observed_train': [asdict(c) for c in train],
                       'repository_patch': {'include': scoped.include, 'base': base},
                       'note': 'Apply this patch to trusted config; prefer incremental gates '
                               'and permutation/guided ordering before running rco optimize.'}
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    except (ValueError, RuntimeError, OSError, TypeError, KeyError) as exc:
        print(f'rco train advice: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
