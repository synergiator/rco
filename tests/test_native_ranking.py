import random
import sys

import pytest

from rco.errors import RunError
from rco.runner import run_optimize
from rco.search.adaptive import posterior, rust_posterior
from tests.conftest import make_config
from tests.fixtures import build_textual_conflict


def test_native_backend_is_optional_and_explicit(monkeypatch):
    monkeypatch.setitem(sys.modules, "rco_rank_native", None)
    with pytest.raises(RunError, match="native"):
        rust_posterior([1], [])


def test_native_parity_and_bad_shapes():
    native = pytest.importorskip("rco_rank_native")
    rng = random.Random(190)
    for bits in (0, 1, 63, 64, 65, 123, 4097):
        queries = [rng.getrandbits(bits) for _ in range(24)]
        samples = [(rng.getrandbits(bits), bool(i % 3)) for i in range(47)]
        for seen in [[], samples]:
            assert rust_posterior(queries, seen) == posterior(queries, seen)
    for args in [(b"", b"", b"", 0), (b"x", b"", b"", 8), (b"", b"a" * 8, b"\x02", 8)]:
        with pytest.raises(ValueError):
            native.posterior(*args)


def test_git_release_matches_python(repo_factory, tmp_path):
    pytest.importorskip("rco_rank_native")
    repo = repo_factory(build_textual_conflict)

    def run(scorer):
        config = make_config(
            "test -d src", max_evaluations=5, adaptive={"rounds": 5, "scorer": scorer}
        )
        report, result = run_optimize(
            repo_path=str(repo),
            base_ref=None,
            config=config,
            config_path=None,
            output_dir=tmp_path / scorer,
        )
        assert report["search"]["adaptive"]["scorer"] == scorer
        return (
            report["release_candidate"]["result_sha"],
            result.upper_bound,
            result.adaptive["operators"],
            result.adaptive["weights"],
        )

    assert run("python") == run("rust")
