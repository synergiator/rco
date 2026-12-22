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

### Threat model and declared limits (RCO-08)

Local execution (`backend: local`) assumes trusted PRs. Remote provider snapshots (`github`)
contain untrusted code, so the local backend refuses them before any gate runs unless
`verification.allow_untrusted_local: true` is set; `rco inspect` reports the same condition as a
blocking finding. The container backend is the isolated default for untrusted input.

In both backends candidate processes receive an allowlisted environment only (`PATH`, `LANG`,
`LC_ALL`, `LC_CTYPE`, `LC_TIME`, `TZ`) plus declared `verification.env`; provider tokens, SSH
agents, cloud credentials, container sockets and `HOME` are not inherited. In untrusted mode
secret-named `verification.env` values are refused and configured secret values are redacted from
log tails. Git plumbing disables hooks, fsmonitor and credential helpers and ignores user/system
Git configuration while integrating candidate trees.

Containers run read-only with a `noexec,nosuid,nodev` `/tmp`, non-root `--user`, dropped
capabilities, `no-new-privileges`, CPU/memory/PID limits, no network by default, and only the
candidate worktree mounted. Ordinary Docker/Podman isolation is not a complete hostile-code
security boundary, and the gate commands are host-approved while the tests they execute can be
modified by a PR; an external test suite outside the PR's control is the only defence against
deleted or weakened tests. `allow_untrusted_local` restores host execution under the allowlisted
environment and safe Git plumbing and does not sandbox filesystem, process or network access.
