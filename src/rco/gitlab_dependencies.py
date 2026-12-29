"""Read explicit GitLab dependencies; propose policy constraints for human approval."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from rco.config import load_config
from rco.errors import ProviderError
from rco.models import Snapshot
from rco.providers.gitlab import MAX_PAGES, GitLabProvider


def _get(provider: GitLabProvider, url: str) -> Any:
    status, payload = provider.api(url, provider._headers())
    if status != 200:
        raise ProviderError(f'GitLab dependency metadata unavailable (HTTP {status})')
    return payload


def _pages(provider: GitLabProvider, endpoint: str) -> list:
    result = []
    for page in range(1, MAX_PAGES + 1):
        query = urlencode({'per_page': 100, 'page': page})
        payload = _get(provider, f'{endpoint}?{query}')
        if not isinstance(payload, list):
            raise ProviderError('invalid GitLab dependency metadata')
        result.extend(payload)
        if len(payload) < 100:
            return result
    raise ProviderError('dependency metadata pagination cap reached')


def dependency_advice(provider: GitLabProvider, locator: str, snapshot: Snapshot) -> dict:
    project = provider.resolve(locator)
    expected = f'{provider.settings.instance}/{project}.git'
    if snapshot.repo_identity != expected:
        raise ValueError('snapshot and dependency project differ')
    endpoint = f'{provider.settings.instance}/api/v4/projects/{quote(project, safe="")}'
    metadata = _get(provider, endpoint)
    if not isinstance(metadata, dict) or type(metadata.get('id')) is not int:
        raise ProviderError('missing GitLab project identity')
    project_id = metadata['id']
    proposed = set()
    external = []
    issue_links = []
    unavailable = []
    for pr in snapshot.prs:
        mr_endpoint = f'{endpoint}/merge_requests/{pr.id}'
        try:
            rows = _pages(provider, f'{mr_endpoint}/blocks')
        except ProviderError:
            unavailable.append({'iid': pr.id, 'kind': 'dependencies'})
            rows = []
        for row in rows:
            blocker = row.get('blocking_merge_request') if isinstance(row, dict) else None
            if not isinstance(blocker, dict):
                external.append({'dependent': pr.id, 'reason': 'hidden or unreadable blocker'})
                continue
            iid = blocker.get('iid')
            state = blocker.get('state')
            target = blocker.get('target_project_id', blocker.get('project_id'))
            if state == 'merged':
                continue  # This is GitLab governance state, not Git feasibility evidence.
            if (state == 'opened' and target == project_id and type(iid) is int
                    and str(iid) in snapshot.by_id and str(iid) != pr.id
                    and blocker.get('target_branch') == snapshot.base_ref
                    and blocker.get('sha') == snapshot.by_id[str(iid)].sha):
                proposed.add((pr.id, str(iid)))
            else:
                external.append({'dependent': pr.id, 'blocker_project_id': target,
                                 'blocker_iid': iid, 'state': state,
                                 'reason': 'outside pinned candidate scope or changed head'})
        try:
            issues = _pages(provider, f'{mr_endpoint}/closes_issues')
        except ProviderError:
            unavailable.append({'iid': pr.id, 'kind': 'closing issues'})
            issues = []
        for issue in issues:
            if isinstance(issue, dict) and type(issue.get('iid')) is int:
                issue_links.append({'mr': pr.id, 'issue_project_id': issue.get('project_id'),
                                    'issue_iid': issue['iid'], 'state': issue.get('state'),
                                    'labels': issue.get('labels', [])})
    # Never silently change optimization.relations or classify metadata as experimental proof.
    return {'schema': 1, 'repository': expected, 'snapshot_digest': snapshot.snapshot_digest(),
            'proposed_relations': [{'kind': 'depends_on', 'prs': [a, b]}
                                   for a, b in sorted(proposed)],
            'external_or_unresolved_blockers': external, 'closing_issues': issue_links,
            'unavailable': unavailable, 'requires_operator_review': True,
            'proves_incompatibility': False,
            'note': 'Explicit GitLab policy only; merge reviewed relations into trusted config. '
                    'Issue labels and links do not define objective weights.'}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--config', required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if config.repository.provider != 'gitlab':
            raise ValueError('GitLab provider required')
        provider = GitLabProvider(settings=config.repository.gitlab)
        snapshot = provider.snapshot(args.repo, config.repository, None)
        advice = dependency_advice(provider, args.repo, snapshot)
        print(json.dumps(advice, indent=2, sort_keys=True))
        return 0
    except (ValueError, RuntimeError, OSError, TypeError, KeyError) as exc:
        print(f'rco GitLab dependency advice: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
