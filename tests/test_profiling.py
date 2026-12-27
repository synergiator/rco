from rco import profiling
from rco.runner import run_optimize
from tests.conftest import make_config
from tests.fixtures import build_textual_conflict


def test_run_local_inclusive_timers_cover_worker_threads(repo_factory, tmp_path):
    repo = repo_factory(build_textual_conflict)
    report, _ = run_optimize(
        repo_path=str(repo), base_ref=None, config_path=None, output_dir=tmp_path / "out",
        config=make_config("test -f src/pkg/shared.py", mode="exact", workers=3),
    )
    accounting = report["accounting"]
    profile = accounting["profile"]
    assert profile["process_cpu_seconds"] > 0
    events = profile["inclusive"]
    assert events["cache_lookup"]["calls"] == accounting["physical_calls"]
    assert events["gates"]["calls"] == accounting["test_executions"] + 1  # base
    for name in ("snapshot", "git", "base", "search", "fresh"):
        assert events[name]["seconds"] > 0
    assert profiling.report() == {}
