# Optional posterior scorer

Linux with a recent stable Rust compiler (1.88+), CPython 3.12+ and uv, from the repository root:

```sh
uv sync --frozen --group dev
export PYO3_PYTHON="$PWD/.venv/bin/python"
export PYO3_BUILD_EXTENSION_MODULE=1
cargo fmt --manifest-path native/ranking/Cargo.toml --check
cargo test --locked --manifest-path native/ranking/Cargo.toml
cargo clippy --locked --manifest-path native/ranking/Cargo.toml --all-targets -- -D warnings
uvx maturin@1.17.1 build --locked --release --manifest-path native/ranking/Cargo.toml -i "$PYO3_PYTHON"
uv pip install --python "$PYO3_PYTHON" native/ranking/target/wheels/*.whl
.venv/bin/python -c 'import rco_rank_native'
.venv/bin/python -m pytest -q tests/test_native_ranking.py
.venv/bin/python examples/ranking_benchmark.py
```

Use `optimization.adaptive: {rounds: 16, scorer: rust}` with the same environment.
Reinstall the wheel after an exact environment sync. The extension receives packed feature
masks and binary outcomes in memory. It computes the aggregation in the same order as Python.
The engine selection is explicit. Missing native support raises a run error when requested.
Use `scorer: python` (the default) for pure Python. No native binary is needed by normal CI.
