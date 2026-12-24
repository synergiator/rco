"""Error taxonomy shared by the runner, providers and CLI.

Kept in its own module so providers can raise the same fail-closed error type the CLI already
handles, without importing the runner (which imports providers).
"""

from __future__ import annotations


class RunError(RuntimeError):
    """A run cannot proceed; the operator must act rather than receive a substitute result."""


class ProviderError(RunError):
    """The provider cannot produce a snapshot.

    Derives from :class:`RunError` so every CLI entry point fails closed with exit 2 and a
    one-line message instead of a traceback.
    """


class ConfigError(ValueError):
    """Configuration is unusable; the caller must stop rather than substitute a no-op."""


class CheckpointError(RunError):
    """A checkpoint cannot be replayed safely; the operator must start a new isolated run."""


__all__ = ["CheckpointError", "ConfigError", "ProviderError", "RunError"]
