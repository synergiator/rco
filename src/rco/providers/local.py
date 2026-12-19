"""Local repository provider.

Candidate PRs are the refs matching ``refs/heads/pr/*``. This is the milestone-1 behaviour, moved
behind the provider contract unchanged.
"""

from __future__ import annotations

from pathlib import Path

from rco import git_ops
from rco.config import RepositoryConfig
from rco.models import Snapshot
from rco.providers import ProviderError


class LocalProvider:
    """Snapshot a repository that already exists on this machine."""

    name = "local"

    def resolve(self, repo: str) -> str:
        candidate = Path(repo).expanduser()
        if candidate.is_dir():
            return str(candidate.resolve())
        if repo.startswith(("http://", "https://", "git@", "ssh://", "file://")):
            raise ProviderError(
                f"the local provider cannot pin {repo}; clone it locally and pass the path, or "
                "declare a hosted provider"
            )
        raise ProviderError(f"repository not found: {repo}")

    def snapshot(
        self, locator: str, config: RepositoryConfig, base_ref: str | None
    ) -> Snapshot:
        return git_ops.snapshot_local(
            locator,
            base_ref or config.base,
            include_drafts=config.include_drafts,
            include=config.include,
            exclude=config.exclude,
        )


__all__ = ["LocalProvider"]
