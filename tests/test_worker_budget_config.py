import pytest

from rco.config import ConfigError, RunConfig, load_config


def test_worker_budget_defaults_load_and_stay_separate_from_container_limits():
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


def test_impossible_worker_budget_is_rejected_at_load(tmp_path):
    path = tmp_path / "rco.yaml"
    path.write_text(
        "version: 1\nworker_budget:\n  total_ram_mb: 1024\n  ram_mb_per_worker: 2048\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="ram_mb_per_worker.*total_ram_mb"):
        load_config(path)
