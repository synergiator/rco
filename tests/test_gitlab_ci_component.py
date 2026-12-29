from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def test_component_is_opt_in_protected_and_advisory():
    spec, jobs = yaml.safe_load_all((ROOT / 'templates/rco.yml').read_text())
    inputs = spec['spec']['inputs']
    assert 'sha256:' in inputs['image']['regex']
    job = jobs['$[[ inputs.job-name ]]']
    condition = job['rules'][0]['if']
    assert 'CI_COMMIT_REF_PROTECTED' in condition
    assert 'CI_DEFAULT_BRANCH' in condition
    assert 'schedule' in condition and 'web' in condition
    assert job['rules'][-1]['when'] == 'never'
    assert job['allow_failure'] is True
    assert set(job['artifacts']['paths']) == {'.rco-results/report.json', '.rco-results/report.md'}
    assert '"$RCO_CONFIG_PATH"' in job['script'][0]
    assert '"$CI_PROJECT_PATH"' in job['script'][0]
    assert 'git push' not in str(job)


def test_hybrid_example_transfers_only_by_artifacts():
    jobs = yaml.safe_load((ROOT / 'examples/gitlab/hybrid-ci.yml').read_text())
    search = jobs['rco-search']
    assert search['artifacts']['access'] == 'maintainer'
    assert any('gitlab_handoff pack' in item for item in search['script'])
    assert jobs['rco-confirm']['needs'] == [{'job': 'rco-search', 'artifacts': True}]
    assert any('gitlab_handoff confirm' in item for item in jobs['rco-confirm']['script'])
    assert 'git push' not in str(jobs)
