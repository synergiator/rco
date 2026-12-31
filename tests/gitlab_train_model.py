"""Stateful fake GitLab merge-train API backed by real Git merges and gates.

Test-only. Models the queue semantics the real API exposes: ascending car ids,
car-level train status, cumulative pipelines executed in queue order, and
fail-and-restart when a car's pipeline fails. No network access.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from rco import git_ops
from rco.config import GitLabConfig, RunConfig
from rco.models import Outcome
from rco.providers.gitlab import GitLabProvider
from rco.verification import Verifier

BASE = 'main'


@dataclass
class FakeCar:
    id: int
    iid: str
    sha: str
    status: str = 'fresh'
    pipeline_status: str | None = None
    pipeline_sha: str | None = None

    def row(self, base: str) -> dict[str, Any]:
        pipeline = (None if self.pipeline_status is None else
                    {'status': self.pipeline_status, 'sha': self.pipeline_sha})
        return {'id': self.id, 'target_branch': base, 'status': self.status,
                'merge_request': {'iid': int(self.iid), 'state': 'opened'},
                'pipeline': pipeline}


@dataclass
class FakeMergeTrain:
    """A merge train over real Git refs; ``run()`` executes the pending pipelines."""

    repo_path: Path
    remote: Path
    base: str = BASE
    base_sha: str = ''
    project: str = 'group/repo'
    merge_trains_enabled: bool = True
    next_car_id: int = 100
    gate: list[str] = field(default_factory=lambda: [
        'PYTHONPATH=src python -c "import importlib.util; '
        "s=importlib.util.find_spec('pkg.consumer'); "
        "s is None or bool(__import__('pkg.consumer'))\""])
    cars: list[FakeCar] = field(default_factory=list)
    head_shas: dict[str, str] = field(default_factory=dict)
    failures: list[dict[str, Any]] = field(default_factory=list)
    list_status: int = 200
    list_payload: Any = None
    missing_pipeline: bool = False

    @classmethod
    def create(cls, repo_path: Path, tmp_path: Path, *, iids: list[str], **kwargs: Any):
        project_path = 'group/repo'
        remote = tmp_path.joinpath(*project_path.split('/')).with_suffix('.git')
        remote.parent.mkdir(parents=True, exist_ok=True)
        git_ops.run_git(['clone', '--bare', str(repo_path), str(remote)], tmp_path)
        model = cls(repo_path=Path(repo_path), remote=remote, **kwargs)
        for iid in iids:
            sha = git_ops.resolve_commit(Path(repo_path), f'refs/heads/pr/{iid}')
            git_ops.run_git(['update-ref', f'refs/merge-requests/{iid}/head', sha], remote)
            model.head_shas[iid] = sha
        model.base_sha = git_ops.resolve_commit(remote, f'refs/heads/{BASE}')
        return model

    # -- queue ---------------------------------------------------------------------

    def add(self, iid: str) -> FakeCar:
        car = FakeCar(self.next_car_id, iid, self.head_shas[iid])
        self.next_car_id += 1
        self.cars.append(car)
        return car

    def refresh(self, *, base_moved: bool) -> None:
        for car in self.cars:
            car.status = 'stale' if base_moved else 'fresh'

    def _run_car(self, integrated: list[FakeCar], car: FakeCar, workdir: Path,
                 verifier: Verifier) -> tuple[str, str, str | None]:
        worktree = workdir / f'car-{car.id}'
        if worktree.exists():
            shutil.rmtree(worktree)
        git_ops.create_worktree(self.remote, self.base, worktree)
        try:
            order = tuple((c.iid, c.sha) for c in [*integrated, car])
            result = git_ops.integrate(self.remote, worktree, self.base, order)
            if not result.ok:
                return 'failed', 'merge conflict', None
            verdict = verifier.verify(worktree)
            return ('success' if verdict.outcome is Outcome.PASS else 'failed',
                    verdict.outcome.value, result.head_sha)
        finally:
            git_ops.remove_worktree(self.remote, worktree)

    def run(self, workdir: Path) -> None:
        """Execute pending pipelines cumulatively in ascending car id order.

        A failed car leaves the train; successors get new car ids and fresh
        pending pipelines and the queue restarts behind the integrated prefix.
        """
        config = RunConfig.model_validate({
            'verification': {'backend': 'local', 'allow_untrusted_local': True,
                             'policy': 'final', 'test': self.gate}})
        verifier = Verifier(config, workdir_root=workdir)
        integrated: list[FakeCar] = []
        while True:
            pending = [car for car in sorted(self.cars, key=lambda c: c.id)
                       if car.pipeline_status not in ('success', 'failed')]
            if not pending:
                return
            car = pending[0]
            outcome, detail, head_sha = self._run_car(integrated, car, workdir, verifier)
            car.pipeline_status = outcome
            car.pipeline_sha = head_sha
            if outcome == 'success':
                car.status = 'fresh'
                integrated.append(car)
                continue
            self.failures.append({'iid': car.iid, 'car_id': car.id, 'detail': detail,
                                  'prefix': [c.iid for c in integrated]})
            self.cars.remove(car)
            integrated = []
            for successor in self.cars:
                if successor.pipeline_status in ('success', 'failed'):
                    continue
                successor.id = self.next_car_id
                self.next_car_id += 1
                successor.status = 'fresh'
                successor.pipeline_status = None
                successor.pipeline_sha = None

    # -- API -----------------------------------------------------------------------

    def api_transport(self, url: str, headers: dict[str, str]) -> tuple[int, Any]:
        parsed = urlsplit(url)
        parts = parsed.path.split('/')
        # ['', 'api', 'v4', 'projects', '<encoded>', ...]
        if parts[:4] != ['', 'api', 'v4', 'projects'] or len(parts) < 5:
            return 404, None
        query = parse_qs(parsed.query)
        if len(parts) == 5:
            return 200, {'id': 1, 'merge_trains_enabled': self.merge_trains_enabled}
        kind = parts[5]
        if kind == 'merge_requests':
            rows = [{'iid': int(iid), 'sha': sha, 'state': 'opened',
                     'target_branch': self.base, 'draft': False, 'title': f'MR {iid}'}
                    for iid, sha in sorted(self.head_shas.items(), key=lambda p: int(p[0]))]
            return 200, rows
        if kind == 'merge_trains' and len(parts) == 7:
            if self.list_status != 200:
                return self.list_status, self.list_payload or {'message': 'error'}
            if self.list_payload is not None:
                return self.list_status, self.list_payload
            rows = [car.row(self.base) for car in sorted(self.cars, key=lambda c: c.id)
                    if 'active' in query.get('scope', ['active'])]
            if self.missing_pipeline and rows:
                rows[0] = {**rows[0], 'pipeline': None}
            per_page = int(query.get('per_page', ['100'])[0])
            page = int(query.get('page', ['1'])[0])
            start = (page - 1) * per_page
            return 200, rows[start:start + per_page]
        return 404, None

    def provider(self, tmp_path: Path) -> GitLabProvider:
        settings = GitLabConfig(remote=str(tmp_path / '{project}.git'),
                                cache_dir=str(tmp_path / 'cache'))
        return GitLabProvider(settings=settings, api_transport=self.api_transport,
                              environ={})
