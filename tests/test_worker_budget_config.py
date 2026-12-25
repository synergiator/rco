import pytest

from rco.config import ConfigError, ResourceConfig, RunConfig, load_config


def _write_config(tmp_path, body: str):
    path = tmp_path / "rco.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_worker_budget_defaults_cover_every_field():
    budget = RunConfig().worker_budget
    assert budget.worker_cap == 4
    assert budget.total_cpu == 8.0
    assert budget.total_ram_mb == 16384.0
    assert budget.cpu_per_worker == 1.0
    assert budget.ram_mb_per_worker == 2048.0
    assert budget.disk_budget_mb == 102400.0


def test_worker_budget_defaults_stay_separate_from_container_limits():
    config = RunConfig()
    budget = config.worker_budget
    assert budget.worker_cap > 0
    assert budget.total_cpu > 0
    assert budget.total_ram_mb > 0
    assert 0 < budget.cpu_per_worker <= budget.total_cpu
    assert 0 < budget.ram_mb_per_worker <= budget.total_ram_mb
    assert budget.disk_budget_mb > 0
    # Container limits remain a separate declared constraint.
    assert config.resources.cpu_per_worker == 1.0
    assert config.resources.memory_mb_per_worker == 2048


def test_worker_budget_fields_load_from_yaml(tmp_path):
    path = _write_config(
        tmp_path,
        "version: 1\n"
        "worker_budget:\n"
        "  worker_cap: 3\n"
        "  total_cpu: 6.5\n"
        "  total_ram_mb: 12000\n"
        "  cpu_per_worker: 0.5\n"
        "  ram_mb_per_worker: 1024\n"
        "  disk_budget_mb: 2048\n",
    )
    budget = load_config(path).worker_budget
    assert budget.worker_cap == 3
    assert budget.total_cpu == 6.5
    assert budget.total_ram_mb == 12000
    assert budget.cpu_per_worker == 0.5
    assert budget.ram_mb_per_worker == 1024
    assert budget.disk_budget_mb == 2048


def test_container_limits_are_not_equated_with_worker_budget(tmp_path):
    path = _write_config(
        tmp_path,
        "version: 1\n"
        "worker_budget:\n"
        "  worker_cap: 2\n"
        "  total_cpu: 4\n"
        "  total_ram_mb: 4096\n"
        "  cpu_per_worker: 2\n"
        "  ram_mb_per_worker: 2048\n"
        "resources:\n"
        "  cpu_per_worker: 0.25\n"
        "  memory_mb_per_worker: 512\n",
    )
    config = load_config(path)
    # Container limits stay at their declared values; host budget totals do not overwrite them.
    assert config.resources.cpu_per_worker == 0.25
    assert config.resources.memory_mb_per_worker == 512
    assert config.worker_budget.total_cpu == 4
    assert config.worker_budget.total_ram_mb == 4096
    assert config.worker_budget.cpu_per_worker == 2
    assert config.worker_budget.ram_mb_per_worker == 2048
    # A smaller container limit does not constrain the declared host budget.
    assert config.resources.cpu_per_worker != config.worker_budget.cpu_per_worker
    assert config.resources.memory_mb_per_worker != config.worker_budget.ram_mb_per_worker


def test_impossible_worker_budget_is_rejected_at_load(tmp_path):
    path = _write_config(
        tmp_path,
        "version: 1\nworker_budget:\n  total_ram_mb: 1024\n  ram_mb_per_worker: 2048\n",
    )
    with pytest.raises(ConfigError, match="ram_mb_per_worker.*total_ram_mb"):
        load_config(path)


@pytest.mark.parametrize(
    ("body", "pattern"),
    [
        (
            "version: 1\nworker_budget:\n  ram_mb_per_worker: 2048\n  total_ram_mb: 1024\n",
            "ram_mb_per_worker.*total_ram_mb",
        ),
        (
            "version: 1\nworker_budget:\n  cpu_per_worker: 4\n  total_cpu: 2\n",
            "cpu_per_worker.*total_cpu",
        ),
        (
            "version: 1\nworker_budget:\n  worker_cap: 0\n",
            "worker_cap must be at least 1",
        ),
        (
            "version: 1\nworker_budget:\n  total_cpu: 0\n",
            "total_cpu must be finite and positive",
        ),
        (
            "version: 1\nworker_budget:\n  total_ram_mb: 0\n",
            "total_ram_mb must be finite and positive",
        ),
        (
            "version: 1\nworker_budget:\n  cpu_per_worker: 0\n",
            "cpu_per_worker must be finite and positive",
        ),
        (
            "version: 1\nworker_budget:\n  ram_mb_per_worker: 0\n",
            "ram_mb_per_worker must be finite and positive",
        ),
        (
            "version: 1\nworker_budget:\n  disk_budget_mb: 0\n",
            "disk_budget_mb must be finite and positive",
        ),
    ],
)
def test_invalid_worker_budget_is_rejected_at_load(tmp_path, body, pattern):
    path = _write_config(tmp_path, body)
    with pytest.raises(ConfigError, match=pattern):
        load_config(path)


@pytest.mark.parametrize(
    ("field", "value", "pattern"),
    [
        ("total_cpu", -1, "total_cpu must be finite and positive"),
        ("total_ram_mb", -1, "total_ram_mb must be finite and positive"),
        ("cpu_per_worker", -1, "cpu_per_worker must be finite and positive"),
        ("ram_mb_per_worker", -1, "ram_mb_per_worker must be finite and positive"),
        ("disk_budget_mb", -1, "disk_budget_mb must be finite and positive"),
        ("worker_cap", -1, "worker_cap must be at least 1"),
    ],
)
def test_non_positive_worker_budget_fields_are_rejected(field, value, pattern):
    with pytest.raises(ConfigError, match=pattern):
        RunConfig.model_validate({"worker_budget": {field: value}})


def test_resource_config_defaults_remain_independent_constraints():
    resources = ResourceConfig()
    budget = RunConfig().worker_budget
    assert resources.cpu_per_worker == 1.0
    assert resources.memory_mb_per_worker == 2048
    # Container limits are not the host budget totals or per-worker admission budgets.
    assert resources.cpu_per_worker != budget.total_cpu
    assert resources.memory_mb_per_worker != budget.total_ram_mb
