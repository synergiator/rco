"""Transfer an already verified local RC to an independent CI job, without pushing refs.

This is a confirmation protocol, not a remote search backend or a signed attestation.
The worker must use its own trusted gate configuration and isolated execution environment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from rco import git_ops
from rco.config import RunConfig, VerificationPolicy, load_config
from rco.models import Outcome
from rco.verification import Verifier

_SHA = re.compile(r"[0-9a-f]{40}")
_REF = re.compile(r"refs/rco/verified/[0-9a-f]{64}-[0-9a-f]{40}")


def _hash(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n', encoding='utf-8')


def _oid(value: Any) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError('invalid candidate object ID')
    return value


def pack(report: dict[str, Any], repo: Path, destination: Path) -> dict[str, Any]:
    """Export only the actual freshly verified local RC; never trust a report alone."""
    rc = report.get('release_candidate') or {}
    export = report.get('export') or {}
    if (report.get('repository', {}).get('provider') != 'gitlab'
            or report.get('verification_result') != 'PASS'
            or rc.get('verified') is not True or rc.get('fresh_verification') is not True
            or export.get('local_reference') is not True or export.get('published') is not False):
        raise ValueError('expected a freshly verified local GitLab RC')
    commit, tree = _oid(rc.get('result_sha')), _oid(rc.get('tree_sha'))
    ref = export.get('ref', '')
    # The precise immutable ref format is checked before invoking Git.
    if (not isinstance(ref, str) or not _REF.fullmatch(ref)
            or not ref.endswith(commit) or export.get('commit_sha') != commit
            or export.get('tree_sha') != tree or export.get('order') != rc.get('merge_order')):
        raise ValueError('report and export identity disagree')
    if (git_ops.resolve_commit(repo, ref) != commit
            or git_ops.run_git(['rev-parse', f'{commit}^{{tree}}'], repo).stdout.strip() != tree):
        raise ValueError('local export ref does not identify the reported commit/tree')
    destination.mkdir(parents=True, exist_ok=False)
    bundle = destination / 'candidate.bundle'
    git_ops.run_git(['bundle', 'create', str(bundle.resolve()), ref], repo)
    manifest = {'schema': 1, 'ref': ref, 'commit_sha': commit, 'tree_sha': tree,
                'bundle_sha256': _hash(bundle), 'snapshot_digest': export.get('snapshot_digest'),
                'merge_order': rc.get('merge_order')}
    _json(destination / 'manifest.json', manifest)
    return manifest


def confirm(source: Path, config: RunConfig) -> dict[str, Any]:
    """Execute independent final-state gates on the exact transferred commit."""
    if config.repository.provider != 'gitlab':
        raise ValueError('confirmation requires an explicit GitLab provider trust policy')
    if config.verification.policy is not VerificationPolicy.FINAL:
        raise ValueError('handoff supports final-state gates only, not incremental history')
    if not config.verification.has_gates:
        raise ValueError('confirmation requires declared acceptance gates')
    manifest = json.loads((source / 'manifest.json').read_text(encoding='utf-8'))
    commit, tree = _oid(manifest.get('commit_sha')), _oid(manifest.get('tree_sha'))
    ref = manifest.get('ref', '')
    bundle = (source / 'candidate.bundle').resolve()
    if (manifest.get('schema') != 1 or not isinstance(ref, str) or not _REF.fullmatch(ref)
            or not ref.endswith(commit) or _hash(bundle) != manifest.get('bundle_sha256')):
        raise ValueError('invalid or corrupted candidate bundle manifest')
    with tempfile.TemporaryDirectory(prefix='rco-confirm-') as tmp:
        root = Path(tmp)
        repo = root / 'repo.git'
        git_ops.run_git(['init', '--bare', str(repo)], root)
        git_ops.run_git(['bundle', 'verify', str(bundle)], repo)
        git_ops.run_git(['fetch', '--no-tags', str(bundle), f'{ref}:refs/rco/confirm'], repo)
        actual_tree = git_ops.run_git(['rev-parse', f'{commit}^{{tree}}'], repo).stdout.strip()
        if git_ops.resolve_commit(repo, 'refs/rco/confirm') != commit or actual_tree != tree:
            raise ValueError('bundle does not contain the declared candidate commit/tree')
        verifier = Verifier(config, root)
        outcomes = []
        for attempt in range(config.verification.attempts):
            work = git_ops.create_worktree(repo, commit, root / f'attempt-{attempt}')
            try:
                outcomes.append(verifier.verify(work).outcome)
            finally:
                git_ops.remove_worktree(repo, work)
    outcome = outcomes[0] if len(set(outcomes)) == 1 else Outcome.FLAKY
    return {'schema': 1, 'kind': 'independent-final-confirmation', 'commit_sha': commit,
            'tree_sha': tree, 'bundle_sha256': manifest['bundle_sha256'],
            'verification_contract': config.evidence_identity(), 'outcome': str(outcome),
            'attempt_outcomes': [str(item) for item in outcomes],
            'updates_optimizer_evidence': False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    export = sub.add_parser('pack')
    export.add_argument('--report', type=Path, required=True)
    export.add_argument('--repo', type=Path, required=True)
    export.add_argument('--output', type=Path, required=True)
    verify = sub.add_parser('confirm')
    verify.add_argument('--source', type=Path, required=True)
    verify.add_argument('--config', type=Path, required=True)
    verify.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'pack':
            pack(json.loads(args.report.read_text(encoding='utf-8')), args.repo, args.output)
            return 0
        receipt = confirm(args.source, load_config(args.config))
        _json(args.output, receipt)
        return 0 if receipt['outcome'] == 'PASS' else 4
    except (ValueError, OSError, RuntimeError, TypeError, KeyError) as exc:
        # Avoid dumping any underlying Git transport or verification configuration secrets.
        print(f'rco handoff failed ({type(exc).__name__})', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
