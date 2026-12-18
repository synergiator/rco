# Verification runtime

Use explicit setup/build/test steps, immutable container image digest, full configured tests and timeouts (see sample YAML). Record environment identity, commands, exit codes, durations, logs and test reports. Verify base before search; failing base is explicit and normally blocks optimization unless repair mode is enabled. Under `final` allow broken intermediate builds/tests; under `incremental` verify all prefixes as well as final. Freshly verify the selected candidate independently of cached test results before exporting it as verified.

| Outcome | Meaning |
| --- | --- |
| PASS | All required gates succeeded. |
| MERGE_CONFLICT | Git integration could not complete for this sequence. |
| BUILD_FAILURE | Build gate failed. |
| TEST_FAILURE | Test gate failed. |
| TIMEOUT | Time limit; not proof of infeasibility. |
| INFRASTRUCTURE_FAILURE | Runtime/provisioning problem; not a semantic conflict. |
| FLAKY | Inconsistent repeated outcomes; cannot support proof. |
| UNRESOLVED | Missing, ambiguous or incomplete evidence. |

Distinguish setup/infrastructure errors from build/test failures. Define and document retry/reclassification policy; only conclusive evidence is eligible for proof-producing exclusions. Support independently controlled external tests, outside the PR's control, to detect deleted/weakened tests; hidden benchmark verification is scorer-only.

## Project-specific isolation constraints

PR build/test execution is arbitrary untrusted code. Execute only through the configured isolated backend, not host Git hooks or repository CI scripts. Prefer rootless containers on disposable workers/VMs, with CPU/memory/PID/time limits and network disabled for verification by default. Separate trusted dependency provisioning from candidate execution (the example install step may require pre-provisioned wheels or a prepared image). Keep candidate writable state/cache isolated and credentials/control sockets outside evaluation containers. Document that ordinary Docker isolation is not a complete hostile-code security boundary. Do not run external benchmark code until its environment is appropriately isolated.
