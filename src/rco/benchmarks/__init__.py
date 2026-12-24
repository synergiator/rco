"""Offline, deterministic benchmark fixtures, scorer and smoke harness."""

from rco.benchmarks.api import run_manifest, validate_manifest
from rco.benchmarks.fixtures import REQUIRED_CASES
from rco.benchmarks.scorer import score_frozen

__all__ = ["REQUIRED_CASES", "run_manifest", "score_frozen", "validate_manifest"]
