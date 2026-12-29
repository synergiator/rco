"""GitLab MR ingestion. API membership is mandatory; Git refs are not MR state."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from rco import git_ops
from rco.config import GitLabConfig, RepositoryConfig
from rco.errors import ProviderError
from rco.models import Exclusion, PullRequest, Snapshot, digest

_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_SHA = re.compile(r"[0-9a-f]{40}")
MAX_PAGES = 100


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_get(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    try:
        with build_opener(_NoRedirect()).open(Request(url, headers=headers), timeout=30) as r:
            return r.status, json.load(r)
    except HTTPError as exc:
        return exc.code, None
    except (URLError, ValueError, OSError) as exc:
        raise ProviderError("GitLab API transport or response error") from exc


class GitLabProvider:
    name = "gitlab"

    def __init__(self, *, settings: GitLabConfig | None = None,
                 api_transport: Callable[[str, dict[str, str]], tuple[int, Any]] | None = None,
                 environ: Mapping[str, str] | None = None):
        self.settings = settings or GitLabConfig()
        self.api = api_transport or api_get
        self.environ = os.environ if environ is None else environ
        self.notes: tuple[str, ...] = ()

    def resolve(self, repo: str) -> str:
        raw = repo.strip()
        if '://' in raw:
            parsed = urlsplit(raw)
            instance = urlsplit(self.settings.instance)
            if (parsed.scheme, parsed.netloc) != (instance.scheme, instance.netloc):
                raise ProviderError("GitLab URL must match the configured instance")
            prefix = instance.path.rstrip('/') + '/'
            if (parsed.query or parsed.fragment or parsed.username
                    or not parsed.path.startswith(prefix)):
                raise ProviderError("invalid GitLab project URL")
            raw = parsed.path[len(prefix):].rstrip('/')
        raw = raw.removesuffix('.git')
        parts = raw.split('/')
        if len(parts) < 2 or any(not _SEGMENT.fullmatch(p) for p in parts):
            raise ProviderError("expected a GitLab namespace/project path (nested groups allowed)")
        return raw

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": "rco"}
        token = self.environ.get(self.settings.token_env, '').strip()
        if token:
            headers['PRIVATE-TOKEN'] = token
        return headers

    def _open_mrs(self, project: str, base: str) -> dict[str, dict[str, Any]]:
        endpoint = (
            f"{self.settings.instance}/api/v4/projects/{quote(project, safe='')}"
            "/merge_requests"
        )
        results: dict[str, dict[str, Any]] = {}
        for page in range(1, MAX_PAGES + 1):
            query = urlencode(dict(state='opened', scope='all', target_branch=base,
                                   order_by='created_at', sort='asc', per_page=100, page=page))
            status, payload = self.api(f'{endpoint}?{query}', self._headers())
            if status != 200 or not isinstance(payload, list):
                raise ProviderError(
                    f"GitLab MR listing failed (HTTP {status}); no partial snapshot"
                )
            for row in payload:
                if (not isinstance(row, dict) or type(row.get('iid')) is not int
                        or row['iid'] <= 0 or row.get('state') != 'opened'
                        or row.get('target_branch') != base or not isinstance(row.get('sha'), str)
                        or not _SHA.fullmatch(row['sha']) or type(row.get('draft')) is not bool):
                    raise ProviderError(
                        "invalid GitLab MR listing row; refusing ambiguous snapshot"
                    )
                iid = str(row['iid'])
                if iid in results:
                    raise ProviderError("duplicate GitLab MR during pagination; retry snapshot")
                results[iid] = row
            if len(payload) < 100:
                return results
        raise ProviderError("GitLab MR pagination cap reached; no partial snapshot")

    def _git_env(self) -> dict[str, str]:
        token = self.environ.get(self.settings.token_env, '').strip()
        if not token:
            return {}
        auth = base64.b64encode(f'oauth2:{token}'.encode()).decode()
        # Never put credentials in the remote URL, arguments or repository config.
        return {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
                "GIT_CONFIG_KEY_1": "http.followRedirects", "GIT_CONFIG_VALUE_1": "false"}

    def snapshot(self, locator: str, config: RepositoryConfig, base_ref: str | None) -> Snapshot:
        self.notes = ()
        project = self.resolve(locator)
        base = base_ref or config.base
        root = Path(self.settings.cache_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        remote = self.settings.remote.replace('{project}', project) if self.settings.remote else (
            f'{self.settings.instance}/{project}.git')
        # Independent caches avoid concurrent fetch/ref mutation and preserve old snapshot objects.
        cache = Path(tempfile.mkdtemp(prefix=f'{digest(remote)[:12]}-', dir=root))
        try:
            git_ops.run_git(['check-ref-format', f'refs/heads/{base}'], cache)
            git_ops.run_git(['init', '--bare', '-q'], cache)
            git_ops.run_git(['remote', 'add', 'origin', remote], cache)
            rows = self._open_mrs(project, base)
            env = self._git_env() if remote.startswith('https://') else {}
            git_ops.run_git(['fetch', '--no-tags', '--no-recurse-submodules', 'origin',
                             f'+refs/heads/{base}:refs/rco/base'], cache, env=env)
            base_sha = git_ops.resolve_commit(cache, 'refs/rco/base')
            prs, excluded = [], []
            for iid, row in sorted(rows.items(), key=lambda p: int(p[0])):
                ref = f'refs/merge-requests/{iid}/head'
                reason = ('not in include list' if config.include and iid not in config.include
                          else 'explicitly excluded' if iid in config.exclude
                          else 'draft' if row['draft'] and not config.include_drafts else None)
                if reason:
                    excluded.append(Exclusion(iid, ref, reason))
                    continue
                local_ref = f'refs/rco/mr/{iid}'
                git_ops.run_git(['fetch', '--no-tags', '--no-recurse-submodules', 'origin',
                                 f'+{ref}:{local_ref}'], cache, env=env)
                head = git_ops.resolve_commit(cache, local_ref)
                if head != row['sha']:
                    raise ProviderError(f'GitLab MR !{iid} changed during fetch; retry snapshot')
                prs.append(PullRequest(iid, ref, head, str(row.get('title') or ''),
                                       git_ops.changed_files(cache, base_sha, head),
                                       git_ops.changed_lines(cache, base_sha, head), row['draft']))
            # Detect changing membership, target, drafts, or head SHAs during acquisition.
            after = self._open_mrs(project, base)
            before_identity = {i: (r["sha"], r["draft"]) for i, r in rows.items()}
            after_identity = {i: (r["sha"], r["draft"]) for i, r in after.items()}
            if before_identity != after_identity:
                raise ProviderError('GitLab MR population changed during fetch; retry snapshot')
            self.notes = (
                'GitLab open MRs are scoped to the requested target branch; '
                'head refs checked against API SHAs. Approvals are not merge authorization.',
            )
            return Snapshot(str(cache), f'{self.settings.instance}/{project}.git', base, base_sha,
                            tuple(prs), len(rows), git_ops.git_version(), excluded=tuple(excluded))
        except git_ops.GitError:
            shutil.rmtree(cache, ignore_errors=True)
            # Git diagnostics may contain sensitive transport headers. Do not propagate them.
            raise ProviderError(
                'GitLab Git materialization failed; check refs and permissions'
            ) from None
        except BaseException:
            # Failed caches have no valid snapshot; leave no partial result behind.
            shutil.rmtree(cache, ignore_errors=True)
            raise
