from dataclasses import replace

from rco.config import RepositoryConfig
from rco.gitlab_dependencies import dependency_advice
from rco.optimization import Relations
from rco.providers.gitlab import GitLabProvider
from rco.providers.local import LocalProvider
from tests import fixtures


def test_advice_only_explicit_same_project_pinned_dependencies(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = replace(LocalProvider().snapshot(str(repo.path), RepositoryConfig(), None),
                       repo_identity='https://gitlab.com/group/repo.git')
    same = {'iid': 2, 'project_id': 7, 'target_branch': 'main', 'state': 'opened',
            'sha': snapshot.by_id['2'].sha}
    def transport(url, headers):
        if '/merge_requests/' not in url:
            return 200, {'id': 7}
        if '/1/blocks?' in url:
            return 200, [{'blocking_merge_request': same},
                         {'blocking_merge_request': dict(same, project_id=9)},
                         {'blocking_merge_request': dict(same, sha='f'*40)}, {}]
        if '/2/blocks?' in url:
            return 403, None
        if '/1/closes_issues?' in url:
            return 200, [{'iid': 4, 'project_id': 7, 'labels': ['priority::high']}]
        return 200, []
    provider = GitLabProvider(api_transport=transport, environ={})
    result = dependency_advice(provider, 'group/repo', snapshot)
    assert result['proposed_relations'] == [{'kind': 'depends_on', 'prs': ['1', '2']}]
    assert len(result['external_or_unresolved_blockers']) == 3
    assert result['unavailable'] == [{'iid': '2', 'kind': 'dependencies'}]
    assert result['closing_issues'][0]['issue_iid'] == 4
    assert result['requires_operator_review'] and not result['proves_incompatibility']
    # A maintainer may explicitly adopt the policy using the existing relation model.
    relations = Relations.from_config(result['proposed_relations'], snapshot.canonical_ids)
    assert not relations.admissible(['1'])
    assert relations.respects_dependencies(['2', '1'])
    assert not relations.respects_dependencies(['1', '2'])
