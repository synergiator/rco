"""Candidate providers: where a snapshot's PRs come from.

The contract is deliberately narrow, and it is what keeps the rest of the tool provider-agnostic:

    A provider returns a :class:`~rco.models.Snapshot` whose ``repo_path`` is an
    **already materialised local Git repository** containing the base commit and every PR head
    commit it reports. Remote access, authentication, pagination, fork refs and caching are the
    provider's problem, and end at the snapshot boundary.

Because of that, the integration engine, the verifier, the optimizers and the report code never
learn where a PR came from. Adding a provider cannot change a search decision.

Providers are selected by name from configuration. An unknown or not-yet-implemented provider is
an error: silently falling back to another provider would change the meaning of an optimization
run without saying so.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from rco.config import RepositoryConfig, RunConfig
from rco.errors import ProviderError
from rco.models import Snapshot


@runtime_checkable
class Provider(Protocol):
    """Source of an immutable snapshot for one repository."""

    #: Stable identifier used in configuration, reports and error messages.
    name: str

    def resolve(self, repo: str) -> str:
        """Validate and normalise the repository argument for this provider.

        Returns a provider-specific locator (a local path for the local provider, a canonical
        ``owner/name`` for a hosted provider). Raises :class:`ProviderError` when the argument
        is not something this provider can pin reproducibly.
        """
        ...

    def snapshot(self, locator: str, config: RepositoryConfig, base_ref: str | None) -> Snapshot:
        """Produce the pinned snapshot for ``locator``."""
        ...


def select_provider(config: RunConfig) -> Provider:
    """Instantiate the provider named in configuration.

    Only registered providers are selectable. A name that is not registered raises
    :class:`ProviderError` rather than falling back, so a run can never quietly optimize against
    a different source than the one declared.
    """
    from rco.providers.github import GitHubProvider
    from rco.providers.gitlab import GitLabProvider
    from rco.providers.local import LocalProvider

    registry: dict[str, Callable[[], Provider]] = {
        LocalProvider.name: LocalProvider,
        GitLabProvider.name: lambda: GitLabProvider(settings=config.repository.gitlab),
        GitHubProvider.name: lambda: GitHubProvider(settings=config.repository.github),
    }
    requested = config.repository.provider
    if requested not in registry:
        available = ", ".join(sorted(registry))
        raise ProviderError(
            f"provider {requested!r} is not implemented; available providers: {available}"
        )
    return registry[requested]()


__all__ = ["Provider", "ProviderError", "select_provider"]
