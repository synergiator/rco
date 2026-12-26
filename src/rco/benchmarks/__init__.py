"""Offline, deterministic benchmark fixtures, scorer and smoke harness."""

from rco.benchmarks.adapters import (
    DATASET_ADAPTERS,
    NORMALIZED_SCHEMA_ID,
    execute_case,
    execute_manifest,
    load_json_fixture,
    validate_provenance,
)
from rco.benchmarks.api import run_manifest, validate_manifest
from rco.benchmarks.fixtures import REQUIRED_CASES, SECONDARY_CASES, secondary_fixtures
from rco.benchmarks.scorer import score_frozen

__all__ = ["DATASET_ADAPTERS", "NORMALIZED_SCHEMA_ID", "REQUIRED_CASES", "SECONDARY_CASES",
           "execute_case", "execute_manifest", "load_json_fixture", "run_manifest",
           "score_frozen", "secondary_fixtures", "validate_manifest", "validate_provenance"]
