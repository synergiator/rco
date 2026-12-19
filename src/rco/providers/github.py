"""GitHub provider: remote pull-request ingestion behind the provider seam.

The provider's whole job is to turn ``owner/name`` into a local Git repository that already
contains the base commit and every PR head it reports, then to build the :class:`Snapshot` from
that repository. Everything remote ends here: nothing downstream learns that the commits came
from GitHub.

Mechanism, in order:

1. A provider-owned bare cache repository per ``<host>/<owner>/<name>``.
2. One ``git fetch`` that mirrors the default branches and every ``refs/pull/<n>/head``.
   GitHub serves those refs over anonymous HTTPS, including heads from forks, so no token is
   needed to obtain commits. A wildcard refspec transfers the whole ref set in one exchange;
   the REST API is the only part that paginates.
3. The base commit is resolved from the mirrored default branch.
4. PR metadata comes from Git (head commit subject, changed files and lines against the base),
   exactly as the local provider derives it. The GitHub REST API is used **only** when a token
   is available, and only to add what Git cannot express: state (open/closed/merged), the
   draft flag and the PR title.
5. Every PR that cannot be materialised is recorded in ``excluded`` with a reason.

Without a token, ``refs/pull/<n>/head`` cannot distinguish open from merged or closed PRs, and
draft status is unknown. The provider then includes every advertised head and publishes that
limitation in :attr:`GitHubProvider.notes`; it does not claim a PR is open when it cannot tell.
See ``docs/14-github-provider.md``.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from rco import git_ops
from rco.config import GitHubConfig, RepositoryConfig
from rco.models import Exclusion, PullRequest, Snapshot
from rco.providers import ProviderError

#: Local namespace the provider mirrors upstream ``refs/pull/<n>/head`` into.
PULL_NAMESPACE = "refs/rco/pull"

#: Refspec pairs used by every fetch. The leading ``+`` allows force-pushed PR heads.
FETCH_REFSPECS = (
    "+refs/heads/*:refs/remotes/origin/*",
    f"+refs/pull/*/head:{PULL_NAMESPACE}/*",
)

#: Upper bound on REST API pages (100 PRs each). Reaching it is reported, never silent.
MAX_API_PAGES = 50

_SHA = re.compile(r"^[0-9a-f]{40}$")
_SCP = re.compile(r"^(?P<user>[^@/\s]+)@(?P<host>[^:/\s]+):(?P<path>.+)$")
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_USERINFO = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@")

_ApiTransport = Callable[[str, dict[str, str]], tuple[int, Any]]


# --------------------------------------------------------------------------------------
# HTTP transport (stdlib only; injectable so tests never reach the network)
# --------------------------------------------------------------------------------------


def http_get(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    """GET ``url`` and return ``(status, decoded_json)``.

    A 4xx/5xx response is returned as a status rather than raised, so the caller can degrade
    to Git-only metadata. Transport failures raise :class:`OSError`.
    """
    request = Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            payload = response.read()
            return int(response.status), json.loads(payload or b"[]")
    except HTTPError as exc:
        body = exc.read()
        try:
            decoded = json.loads(body or b"{}")
        except json.JSONDecodeError:
            decoded = {}
        return int(exc.code), decoded
    except URLError as exc:
        raise OSError(str(exc.reason)) from exc


# --------------------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------------------


def _redact(text: str, token: str | None = None) -> str:
    """Strip credentials from a message before it reaches a log, a report or an exception."""
    if token:
        text = text.replace(token, "***")
    return _USERINFO.sub(r"\g<scheme>***@", text)


# --------------------------------------------------------------------------------------
# Locator parsing
# --------------------------------------------------------------------------------------


def _template_host(template: str) -> str:
    raw = template.replace("{owner}", "owner").replace("{name}", "name")
    if "://" in raw:
        return (urlsplit(raw).hostname or "").lower()
    match = _SCP.match(raw)
    return match.group("host").lower() if match else ""


def _canonical(repo: str, allowed_hosts: Iterable[str]) -> tuple[str, str]:
    """Normalise a GitHub repository argument to ``(owner, name)`` or raise."""
    raw = (repo or "").strip()
    if not raw:
        raise ProviderError("empty repository argument; expected owner/name or a GitHub URL")

    # A locator may carry a credential (``https://user:token@host/...``). Every message below
    # quotes the argument, so redact it once here rather than at each raise site.
    quoted = repr(_redact(raw))
    host: str | None = None

    if "://" in raw:
        split = urlsplit(raw)
        scheme = split.scheme.lower()
        if scheme not in {"http", "https", "ssh", "git"}:
            raise ProviderError(f"unsupported URL scheme {scheme!r} in {quoted}")
        host = (split.hostname or "").lower()
        path = split.path
    else:
        match = _SCP.match(raw)
        if match:
            host = match.group("host").lower()
            path = match.group("path")
        elif raw.count("/") == 1:
            path = raw
        else:
            raise ProviderError(
                f"{quoted} is not a GitHub repository; expected owner/name, "
                "https://github.com/owner/name or git@github.com:owner/name.git"
            )

    if host is not None:
        allowed = {item for item in allowed_hosts if item}
        if allowed and host not in allowed:
            raise ProviderError(
                f"{quoted} is not a repository this provider can pin: host {host!r} is not "
                f"one of {sorted(allowed)}"
            )

    segments = [item for item in path.split("/") if item]
    if len(segments) != 2:
        raise ProviderError(
            f"{quoted} is not a GitHub repository; expected owner/name, "
            "https://github.com/owner/name or git@github.com:owner/name.git"
        )
    owner, name = segments
    if name.endswith(".git"):
        name = name[:-4]
    for candidate in (owner, name):
        if not candidate or candidate in {".", ".."} or not _NAME.match(candidate):
            raise ProviderError(
                f"{quoted} is not a GitHub repository: invalid segment {candidate!r}"
            )
    return owner, name


# --------------------------------------------------------------------------------------
# API metadata
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ApiPr:
    number: str
    title: str
    state: str
    draft: bool
    merged: bool

    @property
    def open(self) -> bool:
        return self.state == "open"


# --------------------------------------------------------------------------------------
# Snapshot helpers
# --------------------------------------------------------------------------------------


def _refs_in_precedence_order(
    refs: list[tuple[str, str]],
) -> list[tuple[str, str]]:
    """Order ``refs/pull/<n>/head`` names by PR number, canonical spelling first.

    ``git for-each-ref`` sorts lexically, so ``refs/pull/003/head`` precedes
    ``refs/pull/3/head``. Both name PR 3; the canonical (unpadded) ref is the one to trust,
    and the padded spelling is then recorded as a duplicate rather than silently winning.
    """

    def key(entry: tuple[str, str]) -> tuple[int, int, str]:
        suffix = entry[0].rsplit("/", 1)[-1]
        if not suffix.isdigit():
            return (1, 0, entry[0])
        return (0, int(suffix), "" if suffix == str(int(suffix)) else "~" + suffix)

    return sorted(refs, key=key)


class _MetadataCache:
    """Per-cache memo of values that are pure functions of two immutable SHAs.

    A commit subject is a function of one SHA; changed files and changed lines are functions of
    the ``(base, head)`` pair. Caching them costs one small JSON file next to the bare clone and
    turns a repeat snapshot from ~3 s of ``git diff`` into a dictionary lookup. Nothing here
    can go stale: a changed SHA is a different key.
    """

    def __init__(self, cache: Path) -> None:
        self.path = cache.with_suffix(".metadata.json")
        self._data: dict[str, Any] = {"subjects": {}, "diffs": {}}
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            loaded = None
        if isinstance(loaded, dict):
            for section in ("subjects", "diffs"):
                if isinstance(loaded.get(section), dict):
                    self._data[section] = loaded[section]
        self._dirty = False

    def title(self, head_sha: str, repo: Path) -> str:
        subjects = self._data["subjects"]
        if head_sha not in subjects:
            subjects[head_sha] = git_ops.commit_subject(repo, head_sha)
            self._dirty = True
        return str(subjects[head_sha])

    def diff(self, base_sha: str, head_sha: str, repo: Path) -> tuple[tuple[str, ...], int]:
        key = f"{base_sha}:{head_sha}"
        diffs = self._data["diffs"]
        if key not in diffs:
            diffs[key] = [
                list(git_ops.changed_files(repo, base_sha, head_sha)),
                git_ops.changed_lines(repo, base_sha, head_sha),
            ]
            self._dirty = True
        files, lines = diffs[key]
        return tuple(files), int(lines)

    def flush(self) -> None:
        if not self._dirty:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._data, sort_keys=True) + "\n", encoding="utf-8"
            )
        except OSError:  # pragma: no cover - a read-only cache is still usable, just slower
            return
        self._dirty = False


# --------------------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------------------


class GitHubProvider:
    """Fetch a GitHub repository and every pull-request head into a local cache."""

    name = "github"

    def __init__(
        self,
        *,
        settings: GitHubConfig | None = None,
        api_transport: _ApiTransport | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        #: ``None`` means "use the settings declared in the run configuration".
        self._settings = settings
        self._api = api_transport or http_get
        self._environ = environ if environ is not None else os.environ
        #: Limitations of the snapshot most recently produced, for ``rco inspect``.
        self.notes: tuple[str, ...] = ()

    # -- contract ---------------------------------------------------------------------

    def resolve(self, repo: str) -> str:
        settings = self._settings_for(None)
        owner, name = _canonical(repo, self._allowed_hosts(settings))
        return f"{owner}/{name}"

    def snapshot(
        self, locator: str, config: RepositoryConfig, base_ref: str | None
    ) -> Snapshot:
        self.notes = ()
        notes: list[str] = []
        settings = self._settings_for(config)
        owner, name = _canonical(locator, self._allowed_hosts(settings))
        remote_url = self._remote_url(owner, name, settings)
        cache = self._materialise(owner, name, remote_url, settings)

        refs = git_ops.list_refs(cache, f"{PULL_NAMESPACE}/*")
        base = (base_ref or config.base).strip()
        base_sha = self._resolve_base(cache, base)

        api_prs, api_notes, api_complete = self._api_metadata(owner, name, settings)
        notes.extend(api_notes)

        include = [item for item in config.include if item]
        exclude = [item for item in config.exclude if item]

        prs: list[PullRequest] = []
        excluded: list[Exclusion] = []
        seen: dict[str, str] = {}
        advertised: set[str] = set()
        metadata_cache = _MetadataCache(cache)
        #: Forks frequently point several PRs at the same head; derive its diff once.
        diffs: dict[str, tuple[tuple[str, ...], int]] = {}

        for short, _advertised_sha in _refs_in_precedence_order(refs):
            suffix = short.rsplit("/", 1)[-1]
            ref = f"refs/pull/{suffix}/head"
            if not suffix.isdigit():
                excluded.append(
                    Exclusion(id=suffix, ref=ref, reason="unrecognised PR ref")
                )
                continue
            # ``refs/pull/007/head`` and ``refs/pull/7/head`` name the same PR.
            pr_id = str(int(suffix))
            advertised.add(pr_id)
            if pr_id in seen:
                excluded.append(
                    Exclusion(
                        id=pr_id,
                        ref=ref,
                        reason=f"duplicate PR id (also {seen[pr_id]})",
                    )
                )
                continue
            metadata = api_prs.get(pr_id) if api_prs is not None else None
            if api_prs is not None and api_complete and metadata is None:
                # With the complete PR population known, a ref it does not report is a
                # deleted or inaccessible PR rather than a candidate.
                excluded.append(
                    Exclusion(
                        id=pr_id,
                        ref=ref,
                        reason="not reported by the GitHub API (deleted or inaccessible)",
                    )
                )
                continue
            if include and pr_id not in include:
                excluded.append(Exclusion(id=pr_id, ref=ref, reason="not in include list"))
                continue
            if pr_id in exclude:
                excluded.append(Exclusion(id=pr_id, ref=ref, reason="explicitly excluded"))
                continue
            if metadata is not None and not metadata.open:
                reason = "merged PR" if metadata.merged else "closed PR"
                excluded.append(Exclusion(id=pr_id, ref=ref, reason=reason))
                continue
            if metadata is not None and metadata.draft and not config.include_drafts:
                excluded.append(Exclusion(id=pr_id, ref=ref, reason="draft"))
                continue
            head_sha = self._resolve_commit(cache, f"{PULL_NAMESPACE}/{suffix}")
            if head_sha is None:
                excluded.append(
                    Exclusion(id=pr_id, ref=ref, reason="unresolvable ref (not a commit)")
                )
                continue
            title = (
                metadata.title
                if metadata is not None and metadata.title
                else metadata_cache.title(head_sha, cache)
            )
            if head_sha not in diffs:
                diffs[head_sha] = metadata_cache.diff(base_sha, head_sha, cache)
            files, lines = diffs[head_sha]
            seen[pr_id] = ref
            prs.append(
                PullRequest(
                    id=pr_id,
                    ref=ref,
                    sha=head_sha,
                    title=title,
                    changed_files=files,
                    changed_lines=lines,
                    draft=bool(metadata.draft) if metadata is not None else False,
                )
            )
        # An open PR known to the API whose head ref was not advertised must not vanish.
        if api_prs is not None:
            for pr_id, metadata in api_prs.items():
                if metadata.open and pr_id not in advertised:
                    excluded.append(
                        Exclusion(
                            id=pr_id,
                            ref=f"refs/pull/{pr_id}/head",
                            reason=(
                                "open PR without an advertised head ref"
                                if api_complete
                                else "open PR beyond the inspected API pages, without a head ref"
                            ),
                        )
                    )

        prs.sort(key=lambda pr: pr.id.zfill(12))
        excluded.sort(key=lambda item: (item.id.zfill(12), item.ref))
        metadata_cache.flush()

        total_open = (
            len([item for item in api_prs.values() if item.open])
            if api_prs is not None
            else len(refs)
        )
        if api_prs is None:
            notes.append(
                f"total_open_prs counts every advertised {PULL_NAMESPACE} head "
                f"({len(refs)}); without a token merged and closed PRs cannot be told apart "
                "from open ones"
            )

        self.notes = tuple(notes)
        return Snapshot(
            repo_path=str(cache.resolve()),
            repo_identity=git_ops.repo_identity(cache),
            base_ref=base,
            base_sha=base_sha,
            prs=tuple(prs),
            total_open_prs=total_open,
            git_version=git_ops.git_version(),
            excluded=tuple(excluded),
        )

    # -- settings ---------------------------------------------------------------------

    def _settings_for(self, config: RepositoryConfig | None) -> GitHubConfig:
        if self._settings is not None:
            return self._settings
        if config is not None:
            return config.github
        return GitHubConfig()

    @staticmethod
    def _allowed_hosts(settings: GitHubConfig) -> set[str]:
        """Hosts a locator may name.

        The configured remote host and any explicitly declared host. A URL for a host the
        provider cannot fetch from is rejected rather than quietly rewritten onto the
        configured remote.
        """
        hosts = {_template_host(settings.remote)} - {""}
        hosts.update(item.strip().lower() for item in settings.hosts if item.strip())
        return hosts

    @staticmethod
    def _remote_url(owner: str, name: str, settings: GitHubConfig) -> str:
        return settings.remote.replace("{owner}", owner).replace("{name}", name)

    def _token(self, settings: GitHubConfig) -> str:
        return self._environ.get(settings.token_env, "").strip()

    # -- cache ------------------------------------------------------------------------

    def _cache_path(self, owner: str, name: str, settings: GitHubConfig) -> Path:
        root = Path(settings.cache_dir).expanduser()
        if not root.is_absolute():
            root = Path.cwd() / root
        host = _template_host(settings.remote) or "github.com"
        return root / host / owner / f"{name}.git"

    def _materialise(
        self, owner: str, name: str, remote_url: str, settings: GitHubConfig
    ) -> Path:
        """Ensure the cache repository exists, points at ``remote_url`` and is up to date.

        Every call fetches. There is no time-based reuse, so a snapshot can never serve refs
        that the remote has already moved; the cost of a repeat call is the incremental
        transfer, not a clone.
        """
        cache = self._cache_path(owner, name, settings)
        with self._lock(cache):
            cache.parent.mkdir(parents=True, exist_ok=True)
            if not (cache / "HEAD").is_file():
                git_ops.run_git(["init", "--bare", "-q", str(cache)], cache.parent)
                git_ops.run_git(["remote", "add", "origin", remote_url], cache)
            else:
                current = git_ops.run_git(
                    ["config", "--get", "remote.origin.url"], cache, check=False
                ).stdout.strip()
                if current != remote_url:
                    git_ops.run_git(["remote", "set-url", "origin", remote_url], cache)
            self._fetch(cache, remote_url, settings)
        return cache

    def _fetch(self, cache: Path, remote_url: str, settings: GitHubConfig) -> None:
        try:
            git_ops.run_git(
                [
                    "fetch",
                    "--force",
                    "--prune",
                    "--no-tags",
                    "--no-recurse-submodules",
                    "origin",
                    *FETCH_REFSPECS,
                ],
                cache,
            )
        except git_ops.GitError as exc:
            token = self._token(settings)
            raise ProviderError(
                f"cannot fetch {_redact(remote_url, token)}: {_redact(str(exc), token)}"
            ) from exc

    @contextmanager
    def _lock(self, cache: Path) -> Iterator[None]:
        """Serialise fetches into one cache repository across concurrent runs."""
        lock_path = cache.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as handle:
            try:
                import fcntl
            except ImportError:  # pragma: no cover - non-POSIX
                yield
                return
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    # -- resolution -------------------------------------------------------------------

    @staticmethod
    def _resolve_commit(cache: Path, ref: str) -> str | None:
        completed = git_ops.run_git(
            ["rev-parse", "--verify", f"{ref}^{{commit}}"], cache, check=False
        )
        return completed.stdout.strip() if completed.returncode == 0 else None

    def _resolve_base(self, cache: Path, base: str) -> str:
        candidates = [f"refs/remotes/origin/{base}"]
        if _SHA.match(base):
            candidates.append(base)
        candidates.append(base)
        for ref in candidates:
            sha = self._resolve_commit(cache, ref)
            if sha is not None:
                return sha
        fetched = [name for name, _ in git_ops.list_refs(cache, "refs/remotes/origin/*")]
        raise ProviderError(
            f"cannot resolve base {base!r} in {git_ops.repo_identity(cache)}; "
            f"fetched branches: {fetched}"
        )

    # -- API metadata -----------------------------------------------------------------

    def _api_metadata(
        self, owner: str, name: str, settings: GitHubConfig
    ) -> tuple[dict[str, _ApiPr] | None, list[str], bool]:
        """Return ``(metadata by id, limitations, complete)``.

        ``complete`` is false only when the page cap was reached, so the caller can treat an
        unreported ref as unknown instead of as a deleted PR.
        """
        if not settings.api:
            return None, [
                "repository.github.api is false: PR state, draft flag and PR titles are "
                "unavailable; titles are head commit subjects"
            ], False
        token = self._token(settings)
        if not token:
            return None, [
                f"no {settings.token_env} in the environment: PR state (open, merged or "
                "closed), the draft flag and API titles are unavailable, so every advertised "
                "refs/pull/<n>/head is a candidate; titles are head commit subjects"
            ], False

        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "rco",
        }
        collected: dict[str, _ApiPr] = {}
        notes: list[str] = []
        base_url = settings.api_base.rstrip("/")
        page = 1
        while page <= MAX_API_PAGES:
            url = (
                f"{base_url}/repos/{owner}/{name}/pulls"
                f"?state=all&per_page=100&page={page}&sort=created&direction=asc"
            )
            try:
                status, payload = self._api(url, headers)
            except OSError as exc:
                notes.append(
                    "GitHub API unreachable "
                    f"({_redact(str(exc), token)}); metadata degraded to Git-only, so merged "
                    "and closed PRs cannot be excluded"
                )
                return None, notes, False
            if status != 200:
                notes.append(
                    f"GitHub API returned {status}; metadata degraded to Git-only, so merged "
                    "and closed PRs cannot be excluded"
                )
                return None, notes, False
            if not isinstance(payload, list):
                notes.append(
                    "GitHub API returned an unexpected payload; metadata degraded to Git-only"
                )
                return None, notes, False
            for item in payload:
                number = str(item.get("number", ""))
                if not number.isdigit():
                    continue
                collected[number] = _ApiPr(
                    number=number,
                    title=str(item.get("title", "")),
                    state=str(item.get("state", "")),
                    draft=bool(item.get("draft", False)),
                    merged=bool(item.get("merged_at")),
                )
            if len(payload) < 100:
                break
            page += 1
        complete = page <= MAX_API_PAGES
        if not complete:
            notes.append(
                f"GitHub API pagination stopped at {MAX_API_PAGES} pages "
                f"({len(collected)} PRs); PRs beyond that page were not inspected"
            )
        notes.append(
            f"PR state, draft flags and titles came from the GitHub API "
            f"({len(collected)} PRs across {min(page, MAX_API_PAGES)} page(s))"
        )
        return collected, notes, complete


__all__ = ["FETCH_REFSPECS", "PULL_NAMESPACE", "GitHubProvider", "http_get"]
