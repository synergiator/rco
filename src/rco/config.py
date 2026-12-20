"""Declared run configuration: verification policy, ordering policy, resources, budgets.

The configuration is part of the problem definition, never an implementation detail. It is
loaded once, validated, and recorded verbatim in every report and cache identity.
"""

from __future__ import annotations

import os
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from rco.errors import ConfigError
from rco.models import digest

CONFIG_VERSION = 1


class VerificationPolicy(StrEnum):
    """Which integration states must pass the gates."""

    FINAL = "final"
    INCREMENTAL = "incremental"


class OrderingPolicy(StrEnum):
    CANONICAL = "canonical"
    PERMUTATION = "permutation"


class SearchMode(StrEnum):
    EXACT = "exact"
    BUDGETED = "budgeted"


class Backend(StrEnum):
    """Where verification commands execute."""

    LOCAL = "local"
    CONTAINER = "container"


class GitHubConfig(BaseModel):
    """Settings for the ``github`` provider.

    ``extra="forbid"`` matches the rest of the configuration: an unknown key is an error rather
    than a silently ignored setting.
    """

    model_config = ConfigDict(extra="forbid")

    #: Provider-owned bare clone per ``<host>/<owner>/<name>.git``. Relative paths resolve
    #: against the working directory. The default sits inside ``.rco/``, which is gitignored.
    cache_dir: str = ".rco/github-cache"
    #: Remote template. ``{owner}`` and ``{name}`` are substituted; replace the host and scheme
    #: for GitHub Enterprise, or point it at a local mirror or a ``file://`` path in tests.
    remote: str = "https://github.com/{owner}/{name}.git"
    #: Query the REST API when a token is available. ``false`` forces Git-only metadata.
    api: bool = True
    #: Environment variable holding the token. The value is never logged or persisted.
    token_env: str = "GITHUB_TOKEN"
    #: REST API root; change it for GitHub Enterprise.
    api_base: str = "https://api.github.com"
    #: Additional hosts accepted in a repository URL, on top of the configured remote host.
    hosts: list[str] = Field(default_factory=list)

    @field_validator("remote")
    @classmethod
    def _remote_is_a_template(cls, value: str) -> str:
        if "{owner}" not in value or "{name}" not in value:
            raise ValueError("repository.github.remote must contain {owner} and {name}")
        return value

    @field_validator("api_base")
    @classmethod
    def _api_base_is_http(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("repository.github.api_base must be an http(s) URL")
        return value.rstrip("/")


class RepositoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Where candidate PRs come from. Registered providers are listed by
    #: ``rco.providers.select_provider``; an unregistered name is an error, never a fallback.
    provider: str = "local"
    base: str = "main"
    include_drafts: bool = False
    exclude: list[str] = Field(default_factory=list)
    include: list[str] = Field(default_factory=list)
    #: Settings for the ``github`` provider. Declaring them with ``provider: local`` is
    #: accepted but inert; nothing else reads them.
    github: GitHubConfig = Field(default_factory=GitHubConfig)


class VerificationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: VerificationPolicy = VerificationPolicy.FINAL
    backend: Backend = Backend.LOCAL
    image: str | None = None
    image_digest: str | None = None
    setup: list[str] = Field(default_factory=list)
    build: list[str] = Field(default_factory=list)
    test: list[str] = Field(default_factory=list)
    timeout_seconds: int = 600
    attempts: int = Field(default=1, ge=1, le=5)
    env: dict[str, str] = Field(default_factory=dict)
    retain_worktree: bool = False

    @model_validator(mode="after")
    def _container_needs_image(self) -> VerificationConfig:
        if self.backend is Backend.CONTAINER and not self.image:
            raise ValueError("verification.backend=container requires verification.image")
        return self

    @property
    def has_gates(self) -> bool:
        return bool(self.setup or self.build or self.test)


class BoundSource(StrEnum):
    """Which algorithm produced the certified upper bound."""

    SOLVER = "solver"
    MATCHING = "matching"
    EXHAUSTIVE = "exhaustive"


class SolverConfig(BaseModel):
    """CP-SAT bound settings.

    ``enabled`` defaults to ``true``: the model is a relaxation, so its maximum can only be an
    upper bound, and only ``explicit``/``proven`` constraints ever enter it. The soundness risk
    of a solver bound is removed by the provenance rules, not by an off switch, so the default
    is the stronger bound. Every reason not to use it (import failure, unsolved model,
    inconsistent value) degrades to the matching bound and is reported in ``search.bound``.

    ``max_deterministic_time`` bounds the CP-SAT search in deterministic time units. A model not
    solved to optimality cannot certify anything, so it falls back rather than reporting a
    possibly non-optimal value as a bound. The CP-SAT search seed is ``optimization.seed``.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_deterministic_time: float = Field(default=30.0, gt=0)
    #: Cap on proven no-goods added to the model. Dropping a proven no-good only relaxes the
    #: model further, so the bound stays sound while the build time stays predictable.
    max_no_goods: int = Field(default=2000, ge=0)


class OptimizationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: SearchMode = SearchMode.BUDGETED
    ordering: OrderingPolicy = OrderingPolicy.CANONICAL
    workers: int = Field(default=4, ge=1, le=256)
    max_evaluations: int | None = Field(default=1000, ge=1)
    #: Guard against factorial blowup in permutation mode (max subset size to permute).
    max_permutation_size: int = Field(default=6, ge=1, le=10)
    #: Maximum number of ordered candidates enumerated per subset in permutation mode.
    max_permutations_per_subset: int = Field(default=8, ge=1)
    #: Guard for exhaustive reference search (2**K combinations).
    exhaustive_limit: int = Field(default=16, ge=1, le=24)
    wall_clock_seconds: int | None = Field(default=None, ge=1)
    seed: int = 20260101
    #: Optional static relations (from a benchmark oracle, a manifest, or human knowledge).
    relations: list[dict[str, Any]] = Field(default_factory=list)
    solver: SolverConfig = Field(default_factory=lambda: SolverConfig())


class ResourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cpu_per_worker: float = Field(default=1.0, gt=0)
    memory_mb_per_worker: int = Field(default=2048, ge=64)
    network: bool = False


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = CONFIG_VERSION
    repository: RepositoryConfig = Field(default_factory=RepositoryConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    optimization: OptimizationConfig = Field(default_factory=OptimizationConfig)
    resources: ResourceConfig = Field(default_factory=ResourceConfig)

    @field_validator("version")
    @classmethod
    def _version_supported(cls, value: int) -> int:
        if value != CONFIG_VERSION:
            raise ValueError(f"unsupported config version {value}")
        return value

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def config_digest(self) -> str:
        """Digest over the semantics that change verification or search outcomes."""
        payload = self.to_dict()
        return digest(payload)

    def resume_digest(self) -> str:
        """Digest over everything that decides *which* search this is, not how far it goes.

        Identical to :meth:`config_digest` except that the evaluation budget and the wall-clock
        deadline are excluded. Both bound how long a search runs, not what it is searching, and
        a resume exists precisely to change them: "run 12, then continue to 24" must find the
        checkpoint that "run 12" left behind.
        """
        payload = self.to_dict()
        optimization = dict(payload.get("optimization") or {})
        optimization.pop("max_evaluations", None)
        optimization.pop("wall_clock_seconds", None)
        payload["optimization"] = optimization
        return digest(payload)

    def environment_digest(self) -> str:
        """Identity of the verification environment, separate from the search config."""
        verification = self.verification
        return digest(
            {
                "backend": str(verification.backend),
                "image": verification.image,
                "image_digest": verification.image_digest,
                "setup": verification.setup,
                "build": verification.build,
                "test": verification.test,
                "env": verification.env,
                "network": self.resources.network,
            }
        )


KNOWN_TOP_LEVEL = {"version", "repository", "verification", "optimization", "resources"}


def load_config(path: str | os.PathLike[str] | None) -> RunConfig:
    """Load a YAML configuration, or defaults when no path is given."""
    if path is None:
        return RunConfig()
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"configuration file not found: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:  # pragma: no cover - exercised via CLI error path
        raise ConfigError(f"invalid YAML in {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"configuration root must be a mapping: {config_path}")
    unknown = set(raw) - KNOWN_TOP_LEVEL
    if unknown:
        raise ConfigError(f"unknown configuration keys: {sorted(unknown)}")
    try:
        return RunConfig.model_validate(raw)
    except ValueError as exc:
        raise ConfigError(f"invalid configuration {config_path}: {exc}") from exc

