import json

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.gitlab_handoff import confirm, pack
from tests import fixtures


@pytest.fixture
def candidate(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    sha = repo.head('pr/1')
    tree = git_ops.run_git(['rev-parse', f'{sha}^{{tree}}'], repo.path).stdout.strip()
    ref = git_ops.verified_ref_name(snapshot_digest='x', candidate=[('1', sha)],
                                    evidence_identity={}, commit=sha)
    git_ops.export_ref(repo.path, ref, sha)
    report = {'repository': {'provider': 'gitlab'}, 'verification_result': 'PASS',
              'release_candidate': {'verified': True, 'fresh_verification': True,
                                    'result_sha': sha, 'tree_sha': tree, 'merge_order': ['1']},
              'export': {'ref': ref, 'commit_sha': sha, 'tree_sha': tree, 'order': ['1'],
                         'snapshot_digest': 'x', 'local_reference': True, 'published': False}}
    return report, repo.path, tmp_path / 'handoff'


def config(command='git rev-parse --verify HEAD', **verification):
    return RunConfig.model_validate({'repository': {'provider': 'gitlab'},
        'verification': {'backend': 'local', 'allow_untrusted_local': True,
                         'test': [command], **verification}})


def test_exact_commit_receipt(candidate):
    report, repo, target = candidate
    manifest = pack(report, repo, target)
    receipt = confirm(target, config(f'test "$(git rev-parse HEAD)" = "{manifest["commit_sha"]}"',
                                     attempts=2))
    assert receipt['outcome'] == 'PASS'
    assert receipt['attempt_outcomes'] == ['PASS', 'PASS']
    assert receipt['commit_sha'] == manifest['commit_sha']
    assert receipt['updates_optimizer_evidence'] is False


def test_tampered_bundle_is_rejected(candidate):
    report, repo, target = candidate
    pack(report, repo, target)
    with (target / 'candidate.bundle').open('ab') as stream:
        stream.write(b'tampering')
    with pytest.raises(ValueError, match='corrupted'):
        confirm(target, config())


def test_unverified_and_wrong_tree_are_rejected(candidate):
    report, repo, target = candidate
    report['release_candidate']['fresh_verification'] = False
    with pytest.raises(ValueError, match='freshly verified'):
        pack(report, repo, target)
    report['release_candidate']['fresh_verification'] = True
    report['release_candidate']['tree_sha'] = 'f' * 40
    with pytest.raises(ValueError, match='identity disagree'):
        pack(report, repo, target)


def test_confirmation_failure_and_policy(candidate):
    report, repo, target = candidate
    pack(report, repo, target)
    receipt = confirm(target, config('exit 1'))
    assert receipt['outcome'] == 'TEST_FAILURE'
    with pytest.raises(ValueError, match='final-state'):
        confirm(target, config(policy='incremental'))
    cfg = config()
    cfg.verification.allow_untrusted_local = False
    with pytest.raises(ValueError, match='explicit trust'):
        confirm(target, cfg)


def test_tampered_manifest_is_rejected(candidate):
    report, repo, target = candidate
    pack(report, repo, target)
    path = target / 'manifest.json'
    data = json.loads(path.read_text())
    data['tree_sha'] = 'f' * 40
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match='declared candidate'):
        confirm(target, config())
