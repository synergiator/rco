"""Declared run configuration: verification policy, ordering policy, resources, budgets.

The configuration is part of the problem definition, never an implementation detail. It is
loaded once, validated, and recorded verbatim in every report and cache identity.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from rco.errors import ConfigError
from rco.models import digest

CONFIG_VERSION = 1

#: Version of the persisted-evidence schema. Bumping it invalidates every record written under an
#: older version, because the meaning of a stored verdict changed and old records must not be
#: reinterpreted under new semantics.
EVIDENCE_SCHEMA_VERSION = 4

#: Version of the opt-in guided-order policy. Unknown versions are rejected rather than
#: silently interpreted with different ordering semantics.
GUIDED_ORDER_POLICY_VERSION = 1

#: Ambient environment variables candidate gate processes inherit. Everything else (provider
#: tokens, SSH agents, cloud credentials, Docker sockets, HOME) is dropped. Declared
#: ``verification.env`` is added on top; configured values are never part of this allowlist.
ALLOWED_RUNTIME_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "LC_TIME", "TZ")

#: Environment variables whose *values* are never persisted. Their presence is part of identity
#: (a contract that reads a different token store is a different contract); the value is hashed so
#: two different secrets still produce different identities.
SECRET_ENV_MARKERS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "API_KEY",
    "AUTH",
    "COOKIE",
    "SESSION",
)


class VerificationPolicy(StrEnum):
    """Which integration states must pass the gates."""

    FINAL = "final"
    INCREMENTAL = "incremental"


class OrderingPolicy(StrEnum):
    CANONICAL = "canonical"
    PERMUTATION = "permutation"
    GUIDED = "guided"


def _guided_version_error(payload: Any) -> str | None:
    """Diagnose an unsupported guided-order policy version from a raw mapping."""
    if not isinstance(payload, Mapping) or "version" not in payload:
        return None
    version = payload["version"]
    try:
        if int(version) == GUIDED_ORDER_POLICY_VERSION:
            return None
    except (TypeError, ValueError):
        pass
    return f"unsupported guided-order policy version {version}"


def _optimization_version_error(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    guided = payload.get("guided_order")
    return _guided_version_error(guided) if isinstance(guided, Mapping) else None


def _raise_guided_version(exc: ValidationError, message: str | None) -> None:
    if message is not None:
        raise ConfigError(message) from exc
    raise exc


def _worker_budget_error(exc: ValidationError) -> str | None:
    """Diagnose impossible worker admission budgets from a validation failure."""
    messages: list[str] = []
    for error in exc.errors():
        loc = tuple(str(part) for part in error.get("loc", ()))
        cause = error.get("ctx", {}).get("error")
        text = str(cause) if cause is not None else str(error.get("msg", ""))
        if "worker_budget." in text or "worker_budget" in loc:
            messages.append(text)
    if not messages:
        return None
    return "; ".join(dict.fromkeys(messages))


def _raise_worker_budget(exc: ValidationError, message: str | None) -> None:
    if message is not None:
        raise ConfigError(message) from exc
    raise exc


class GuidedOrderPolicy(BaseModel):
    """Versioned, bounded policy for opt-in guided ordering (default ordering stays canonical)."""

    model_config = ConfigDict(extra="forbid")

    version: int = GUIDED_ORDER_POLICY_VERSION
    max_candidates: int = Field(default=8, ge=1, le=256)

    def __init__(self, **data: Any) -> None:
        message = _guided_version_error(data)
        if message is not None:
            raise ConfigError(message)
        super().__init__(**data)

    @classmethod
    def model_validate(cls, obj: Any, *args: Any, **kwargs: Any) -> GuidedOrderPolicy:
        try:
            return super().model_validate(obj, *args, **kwargs)
        except ValidationError as exc:
            _raise_guided_version(exc, _guided_version_error(obj))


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


class GitLabConfig(BaseModel):
    """GitLab.com or self-managed HTTPS instance; tokens are environment-only."""

    model_config = ConfigDict(extra="forbid")
    instance: str = "https://gitlab.com"
    cache_dir: str = ".rco/gitlab-cache"
    token_env: str = "GITLAB_TOKEN"
    remote: str | None = None  # Explicit local mirror template for offline testing.

    @field_validator("instance")
    @classmethod
    def _instance_url(cls, value: str) -> str:
        from urllib.parse import urlsplit

        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise ValueError("GitLab instance must be a credential-free HTTPS URL")
        return value.rstrip("/")

    @field_validator("remote")
    @classmethod
    def _local_mirror(cls, value: str | None) -> str | None:
        if value is not None and (not value.startswith("/") or "{project}" not in value
                                  or "://" in value):
            raise ValueError("GitLab remote override must be an absolute local {project} template")
        return value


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
    gitlab: GitLabConfig = Field(default_factory=GitLabConfig)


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
    #: Logical trials for final re-verification of the ranked candidate shortlist, separate
    #: from the search budget. One unit is one candidate's independent recheck.
    final_verification_budget: int = Field(default=5, ge=1)
    env: dict[str, str] = Field(default_factory=dict)
    retain_worktree: bool = False
    #: Explicit opt-in to execute gates locally for a remote (untrusted) provider snapshot.
    #: The local backend assumes trusted PRs; without this flag a remote provider with a local
    #: backend is refused before any gate runs. Use the container backend or opt in deliberately.
    allow_untrusted_local: bool = False

    @field_validator("setup", "build", "test")
    @classmethod
    def _no_blank_commands(cls, value: list[str]) -> list[str]:
        """A whitespace-only command is a no-op that would read as a passed gate."""
        for command in value:
            if not command.strip():
                raise ValueError("verification gate commands must not be empty or whitespace")
        return value

    @model_validator(mode="after")
    def _container_needs_image(self) -> VerificationConfig:
        if self.backend is Backend.CONTAINER and not self.image:
            raise ValueError("verification.backend=container requires verification.image")
        return self

    @property
    def has_gates(self) -> bool:
        """True when at least one *acceptance* gate is declared.

        ``setup`` provisions the environment and says nothing about the candidate; a
        setup-only configuration is not a verification. Use ``has_any_commands`` if the
        question is whether anything will execute.
        """
        return bool(self.build or self.test)

    @property
    def has_any_commands(self) -> bool:
        return bool(self.setup or self.build or self.test)

    @property
    def coverage_level(self) -> str:
        """How strong the declared acceptance evidence is.

        ``tested`` — at least one test gate; ``build-verified`` — build only, so the code
        compiles but no test asserted behaviour; ``none`` — no acceptance gate at all.
        """
        if self.test:
            return "tested"
        if self.build:
            return "build-verified"
        return "none"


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


class AdaptiveConfig(BaseModel):
    """Extra, budget-sharing destroy/repair rounds. Disabled by default."""

    model_config = ConfigDict(extra="forbid")
    rounds: int = Field(default=0, ge=0, le=10000)
    width: int = Field(default=24, ge=1, le=256)
    bayesian: bool = True
    scorer: Literal["python", "rust"] = "python"
    sampler: Literal["off", "anneal", "qaoa"] = "off"
    exploration: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    overlap_cost: float = Field(default=1.0, ge=0, allow_inf_nan=False)


class OptimizationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            _raise_guided_version(exc, _optimization_version_error(data))

    @classmethod
    def model_validate(cls, obj: Any, *args: Any, **kwargs: Any) -> OptimizationConfig:
        try:
            return super().model_validate(obj, *args, **kwargs)
        except ValidationError as exc:
            _raise_guided_version(exc, _optimization_version_error(obj))

    mode: SearchMode = SearchMode.BUDGETED
    prefix_pruning: bool = False
    object_integration: bool = False
    adaptive: AdaptiveConfig = Field(default_factory=AdaptiveConfig)
    ordering: OrderingPolicy = OrderingPolicy.CANONICAL
    #: Versioned guided-order policy consumed only when ``ordering: guided`` is selected.
    guided_order: GuidedOrderPolicy = Field(default_factory=GuidedOrderPolicy)
    workers: int = Field(default=4, ge=1, le=256)
    max_evaluations: int | None = Field(default=1000, ge=1)
    #: Legacy subset-size guard retained for configuration compatibility; permutation
    #: generation is now lazily budget-bounded and no longer falls back to canonical-only.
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


class WorkerBudgetConfig(BaseModel):
    """Declared host-level admission budgets for parallel evaluation workers.

    These budgets are distinct from the declared container limits in :class:`ResourceConfig`:
    host resources are never treated as a container quota, and a container limit never enlarges
    the host budget.
    """

    model_config = ConfigDict(extra="forbid")

    worker_cap: int = 4
    total_cpu: float = 8.0
    total_ram_mb: float = 16384.0
    cpu_per_worker: float = 1.0
    ram_mb_per_worker: float = 2048.0
    disk_budget_mb: float = 102400.0

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            _raise_worker_budget(exc, _worker_budget_error(exc))

    @classmethod
    def model_validate(cls, obj: Any, *args: Any, **kwargs: Any) -> WorkerBudgetConfig:
        try:
            return super().model_validate(obj, *args, **kwargs)
        except ValidationError as exc:
            _raise_worker_budget(exc, _worker_budget_error(exc))

    @model_validator(mode="after")
    def _valid_budget(self) -> WorkerBudgetConfig:
        problems: list[str] = []
        if self.worker_cap <= 0:
            problems.append(
                f"worker_budget.worker_cap must be at least 1, got {self.worker_cap!r}"
            )
        for field in (
            "total_cpu",
            "total_ram_mb",
            "cpu_per_worker",
            "ram_mb_per_worker",
            "disk_budget_mb",
        ):
            value = getattr(self, field)
            if not math.isfinite(value) or value <= 0:
                problems.append(
                    f"worker_budget.{field} must be finite and positive, got {value!r}"
                )
        if self.cpu_per_worker > self.total_cpu:
            problems.append(
                f"worker_budget.cpu_per_worker ({self.cpu_per_worker:g}) exceeds "
                f"worker_budget.total_cpu ({self.total_cpu:g})"
            )
        if self.ram_mb_per_worker > self.total_ram_mb:
            problems.append(
                f"worker_budget.ram_mb_per_worker ({self.ram_mb_per_worker:g}) exceeds "
                f"worker_budget.total_ram_mb ({self.total_ram_mb:g})"
            )
        if problems:
            raise ConfigError("; ".join(problems))
        return self


class ResourceConfig(BaseModel):
    """Declared container limits (not host admission budgets; see :class:`WorkerBudgetConfig`)."""

    model_config = ConfigDict(extra="forbid")

    cpu_per_worker: float = Field(default=1.0, gt=0)
    memory_mb_per_worker: int = Field(default=2048, ge=64)
    network: bool = False


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as exc:
            budget_error = _worker_budget_error(exc)
            if budget_error is not None:
                raise ConfigError(budget_error) from exc
            _raise_guided_version(exc, _optimization_version_error(data.get("optimization")))

    @classmethod
    def model_validate(cls, obj: Any, *args: Any, **kwargs: Any) -> RunConfig:
        try:
            return super().model_validate(obj, *args, **kwargs)
        except ValidationError as exc:
            budget_error = _worker_budget_error(exc)
            if budget_error is not None:
                raise ConfigError(budget_error) from exc
            payload = obj.get("optimization") if isinstance(obj, Mapping) else None
            _raise_guided_version(exc, _optimization_version_error(payload))

    version: Literal[1] = CONFIG_VERSION
    repository: RepositoryConfig = Field(default_factory=RepositoryConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    optimization: OptimizationConfig = Field(default_factory=OptimizationConfig)
    resources: ResourceConfig = Field(default_factory=ResourceConfig)
    worker_budget: WorkerBudgetConfig = Field(default_factory=WorkerBudgetConfig)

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
        # The final-verification budget bounds how many candidates are rechecked, not what a
        # verification means and not which search this is; raising it continues the same run.
        verification = dict(payload.get("verification") or {})
        verification.pop("final_verification_budget", None)
        payload["verification"] = verification
        # The allowlisted ambient environment is part of what a checkpoint was recorded under.
        payload["runtime_env"] = self._env_identity(self._allowed_runtime_env())
        return digest(payload)

    @staticmethod
    def _allowed_runtime_env() -> dict[str, str]:
        return {key: os.environ[key] for key in ALLOWED_RUNTIME_ENV if key in os.environ}

    def environment_digest(self) -> str:
        """Identity of the verification environment, separate from the search config.

        Retained as the single-value form so existing callers and stored keys keep working; it is
        the digest of :meth:`evidence_identity`, which is the readable record.
        """
        return digest(self.evidence_identity())

    def evidence_identity(self) -> dict[str, Any]:
        """The full contract a stored verdict was produced under.

        A cached verdict answers "under exactly this contract, what happened to this candidate?".
        Every input that can change the answer belongs here. The search budget and deadline do
        not: they decide how far a search runs, not what one verification means, and a resume
        exists to raise them.

        ``reusable`` says whether persistent reuse is permitted at all. An unpinned container
        image is a mutable reference: the tag may resolve to a different image tomorrow, so the
        identity is recorded but cannot vouch for a replay. Refusing reuse is the conservative
        answer; resolving the tag to a digest needs an engine and is done by the verifier.
        """
        verification = self.verification
        image_pinned = self.backend_pinned_image()
        return {
            "schema_version": EVIDENCE_SCHEMA_VERSION,
            **({"integration": "objects-v1"} if self.optimization.object_integration else {}),
            "backend": str(verification.backend),
            "image": verification.image,
            "image_digest": verification.image_digest,
            "setup": list(verification.setup),
            "build": list(verification.build),
            "test": list(verification.test),
            "attempts": verification.attempts,
            "timeout_seconds": verification.timeout_seconds,
            "policy": str(verification.policy),
            # Hashed, not raw: identity must distinguish two contracts without persisting secrets.
            "env": self._env_identity(verification.env),
            # The allowlisted ambient values candidate code actually inherits. A different
            # PATH/toolchain is a different execution contract.
            "runtime_env": self._env_identity(self._allowed_runtime_env()),
            "resources": {
                "cpu_per_worker": self.resources.cpu_per_worker,
                "memory_mb_per_worker": self.resources.memory_mb_per_worker,
                "network": self.resources.network,
            },
            "reusable": image_pinned,
        }

    def backend_pinned_image(self) -> bool:
        """Whether the backend's mutable references are all pinned.

        A local backend has no image, so it is pinned by construction. A container backend needs
        an explicit digest; the tag alone is not an identity.
        """
        if self.verification.backend is not Backend.CONTAINER:
            return True
        return bool(self.verification.image_digest)

    @staticmethod
    def _env_identity(env: dict[str, str]) -> dict[str, str]:
        """Environment as part of identity, with secret values replaced by a digest.

        Two runs that see different secrets are different contracts, so the value must affect the
        identity. It must not appear in the identity, because identities are written to reports
        and to the store.
        """
        recorded: dict[str, str] = {}
        for key in sorted(env):
            value = env[key]
            upper = key.upper()
            if any(marker in upper for marker in SECRET_ENV_MARKERS):
                recorded[key] = "sha256:" + digest(value)
            else:
                recorded[key] = value
        return recorded


KNOWN_TOP_LEVEL = {
    "version",
    "repository",
    "verification",
    "optimization",
    "resources",
    "worker_budget",
}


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

