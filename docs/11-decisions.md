# Decision records

Short, dated records of decisions that shaped the implementation. Each states the decision, the
reason, and the consequence accepted with it.

---

## ADR-001 — Milestone 1 scope: local repositories, declared gates

**Decision.** Ship a vertical slice over local repositories whose candidate PRs live at
`refs/heads/pr/<id>`, with verification commands declared in configuration. GitHub ingestion and
CP-SAT start in milestones 4 and 2.

**Reason.** The search correctness questions (non-monotonicity, evidence scoping, honest bounds)
are independent of the provider. A local snapshot isolates them from network, pagination and
fork-ref failures, so they can be tested against real Git fixtures.

**Cost.** The tool is not yet usable on a live GitHub queue. `rco optimize --repo <url>` fails
with an explicit message rather than cloning something it cannot pin reproducibly.

---

## ADR-002 — Integration stops at the first conflicting step

**Decision.** An ordered candidate whose step *i* conflicts ends there. The states recorded
before the conflict are kept as evidence.

**Reason.** Git cannot merge onto a conflicted index, so continuing would require inventing a
resolution. A sequence whose intermediate states do not merge is inadmissible under both the
`final` and `incremental` policies, so no admissible candidate is lost.

**Cost.** The "merge a later PR that un-conflicts an earlier one" pattern is not explored. It is
also not admissible under the declared policies, so it is out of scope rather than overlooked.

---

## ADR-003 — The certified upper bound is matching-based, and stays at K without relations

> **Superseded in part by [ADR-011](#adr-011--a-cp-sat-bound-is-certifying-only-through-its-provenance-filter)**
> for the *derivation* of the bound. The rule below that observed failing subsets never raise a
> bound is unchanged: ADR-011 only admits failures it can prove over the whole declared order
> space, which is a strictly narrower use of the same evidence. The matching bound remains the
> fallback whenever the solver is unavailable, unsolved or inconsistent.

**Decision.** Compute the bound as a greedy maximal matching over the incompatibility graph plus
must-exclude and broken-dependency propagation. Never derive a bound from observed failing
subsets.

**Reason.** Feasibility is not monotone: a PR that fails alone can pass in a larger set
(`tests/fixtures.py::build_jointly_green`). Any rule of the form "S failed, so nothing
containing S can pass" is unsound, and so is "the PR failed alone, so it cannot be selected".

**Cost.** With no declared relations the upper bound equals K, so a six-PR repository reports a
certified gap even when four PRs verify. Reports say so explicitly rather than dressing up an
estimate as a bound. The CP-SAT model in ADR-011 improves this only where real constraints are
declared or provable.

---

## ADR-004 — A single observed failure generates exactly one no-good

**Decision.** Record a conclusive failure of set S as `Σ(1−x_i for i∈S) + Σ x_i for i∉S ≥ 1` —
excluding that assignment only — and label its scope in the report.

**Reason.** Under canonical ordering the failure is evidence about that order and that set. The
specification is explicit that a failed order does not invalidate other orders, and a failed
subset does not invalidate its supersets.

**Cost.** No-goods provide weak pruning. The adaptive search compensates with repair-by-inclusion
and seeded subsets rather than aggressive exclusion.

---

## ADR-005 — A fresh re-verification gates every exported release candidate

**Decision.** After search, the selected candidate is re-integrated and re-verified outside the
cache. Only a fresh `PASS` exports a ref and marks the report's `release_candidate.verified`.

**Reason.** Cached evidence may be stale if the environment drifted outside the recorded
identity. Exporting an unverified commit as verified is the one failure mode that would make the
tool actively harmful.

**Cost.** Every run pays for at least one extra integration plus gate execution.

---

## ADR-006 — Parallelism only inside level-synchronous batches

**Decision.** Candidates are generated deterministically, submitted as an ordered batch, and
consumed in submission order. Worker completion order never reaches a decision.

**Reason.** The specification requires identical selections for identical inputs, seeds and
outcomes. A thread returning first must not change which subset is tried next.

**Cost.** Search cannot react to a batch result before the whole batch finishes, which wastes
work when an early candidate already settles the level. Measured on the demo: 40 evaluations for
a 6-PR instance.

---

## ADR-007 — Flakiness detection costs an explicit `attempts > 1`

**Decision.** `verification.attempts` defaults to 1. When it is greater than 1, every attempt
runs and a disagreement is classified `FLAKY`, which is inconclusive and blocks a proof.

**Reason.** Re-running everything by default would multiply verification cost for a benefit most
runs do not need. Making the cost explicit keeps the default honest and cheap.

**Cost.** A flaky suite is only detected when the operator asks for it.

---

## ADR-008 — Refuse to report `PASS` with no declared gates

**Decision.** Empty `verification.setup/build/test` yields `UNRESOLVED` for every candidate and
`rco inspect` exits 3.

**Reason.** Discovering test commands by convention would silently redefine the meaning of
"verified" per repository, and inventing a no-op gate would report success for doing nothing.

**Cost.** First use requires writing configuration by hand. This is intentional.

---

## ADR-009 — Permutation search evaluates every declared order of a subset

**Decision.** The whole-set probe, seeded random subsets and repair-by-inclusion evaluate each
subset in the orders declared by the ordering policy, stopping at the first PASS. The order list
is canonical, then reversed canonical, then seeded samples.

**Reason.** These three steps originally tried only the canonical order, which made
`ordering: permutation` largely inert outside the greedy baselines: a set that passed in another
order was recorded as a failure. Measured consequence on the six-PR interactions fixture under
`incremental`: 3 PRs selected instead of 4. Reversal is included because "producer before
consumer" is frequently the reverse of PR-number order.

**Cost.** Permutation runs cost 3–4x more evaluations than canonical ones (159 vs 40 on the
same fixture), and they are still sampled rather than exhaustive, so the optimality claim stays
scoped to the sampled order space.

---

## ADR-010 — Providers produce materialised local repositories, nothing more

**Decision.** A provider's only output is a `Snapshot` whose `repo_path` is a local Git
repository already containing the base and every PR head. Provider selection is by name, and an
unregistered name is an error rather than a fallback.

**Reason.** Two workstreams need to proceed in parallel: CP-SAT certified bounds and GitHub
ingestion. Without a boundary, both edit the same snapshot construction and bound reporting, and
the second one to land reshapes the contract the first built against. With the boundary, the
search provably cannot depend on provenance
(`tests/test_providers.py::test_seam_keeps_the_search_provider_agnostic`).

**Cost.** GitHub ingestion must materialise commits locally before optimization starts, so a
remote snapshot costs a clone/fetch and some disk. That cost buys offline replay, which the
benchmark protocol requires anyway. An unimplemented provider fails loudly instead of letting a
run proceed against an unintended source.

---

## ADR-011 — A CP-SAT bound is certifying only through its provenance filter

**Decision.** Certify the upper bound by maximising `Σ x_i` over a CP-SAT model containing only
`explicit` (declared) and `proven` (conclusively established over the whole declared order space)
constraints. Record `heuristic` constraints in the report and keep them out of the model. Enable
the solver by default, and fall back to the matching bound whenever the model is unavailable,
unsolved, or inconsistent with a verified incumbent — reporting the degradation every time.

**Reason.** The matching bound certifies K with no declared relations, which on the six-PR demo
meant certifying 6 while 4 verify: a gap no amount of search could close. A CP-SAT model over the
declared relations is a relaxation, so its maximum is a valid upper bound and combines
incompatibilities, dependencies and all-or-nothing groups exactly.

The soundness risk is not in the solver but in what is fed to it. Under `permutation` ordering the
explored orders are a **sample** (`max_permutations_per_subset`), so "subset S failed" is not even
expressible: the same set may pass in an order the search never tried. Certifying such a no-good
could exclude the true optimum. Under `canonical` ordering a set has exactly one candidate order,
so a conclusive failure does prove that set infeasible. Encoding the distinction as provenance and
admitting only two classes is what makes the bound sound; an off switch could not.

**Cost.** `ortools` is a ~30 MB compiled dependency (wheels for cp312 and cp313, import 0.23 s).
Measured on the demo, canonical `final`: bound 6 → 4 and `FEASIBLE` → `OPTIMAL`, with evaluation
counts unchanged. The permutation rows stay at 6 with zero certified constraints, which is the
rule refusing to certify sampled evidence rather than a solver weakness. Higher-order prohibitions
and duplicate/supersession policies are not modelled, so the bound is exact only over what the
declared problem expresses.

---

## ADR-012 — GitHub ingestion uses refs/pull, and admits when it cannot tell open from merged

**Decision.** Ingest GitHub pull requests from `refs/pull/<n>/head` fetched into a provider-owned
bare clone, which needs no credentials and includes heads from forks. Use the token-authenticated
REST API only as optional enrichment. When no token is available, include every advertised head
and publish the limitation in the snapshot notes and in `rco inspect`, rather than filtering on a
guess.

**Reason.** `refs/pull/<n>/head` is the only metadata-free source that covers fork PRs, and it
fetches anonymously (28 refs on a live repository, measured). The API would let the provider filter
merged, closed and draft PRs and read titles, but requiring a token would make the provider
unusable in CI and in air-gapped evaluation, and inferring state from refs is impossible: the ref
survives both merge and close.

The alternative — silently treating every advertised head as open — would misreport the problem
being optimized. A repository with 40 merged PRs and 2 open ones would look like a 42-way
selection problem, and the resulting "release candidate" would be built from already-merged work.
Reporting the limitation keeps the output usable while making its scope explicit.

**Cost.** Token-free runs are restricted to repositories where merged heads do not matter, or where
the operator accepts the caveat; for a real public-OSS demonstration the token path is the honest
one. Tokens are read from the environment, redacted from every message and never persisted, so a
leaked report cannot leak a credential. The cache (`.rco/github-cache` by default) is already
gitignored.

## ADR-013 — Resume replays recorded observations, and tracks progress on every run

**Decision.** A run always records its search progress; a run that exhausts its budget persists it
and a later `resume` continues from it. The persisted unit is the *observation* — one evaluated
ordered candidate and its outcome — and resuming replays those observations instead of executing
them again. Progress is identified by the snapshot and a resume digest that excludes
`max_evaluations` and `wall_clock_seconds`.

**Reason.** The search is deterministic given (snapshot, configuration, observations) and consults
no wall clock or thread completion order, so replaying the observation list reconstructs exactly
the state the interrupted run was in. The cheaper-looking alternative, recording *proposals*, does
not reconstruct anything: proposals are derived from observations, and the whole-set probe, delta
debugging and greedy steps each consume budget, so the proposal sequence alone cannot say which
evaluations were spent.

Resume cannot be keyed on the plain configuration digest, because the budget is part of it. Keying
it there makes "run 12, then continue to 24" fail to find its own checkpoint — the exact defect the
first implementation had, caught by the tests before delivery. Budget and deadline bound how far a
search goes; a resume exists to raise them, so they are excluded from the identity and recorded
inside the checkpoint instead.

**Cost.** The checkpoint carries the whole observation list, so its size grows with the search: a
run that spends 300 evaluations stores 300 entries. This is bounded by the evaluation budget, which
is operator-declared, and it is the price of exactness. Replay is not free either — a resumed run
re-walks the proposal sequence, it just does not re-execute verification — so the report publishes
`replayed` and `executed` counts separately rather than presenting the total as work done now.

---

## ADR-014 — A cardinality level is closed only by conclusive failures on that level

**Decision.** The exhaustive sweep reports `OPTIMAL` only when every cardinality above the pass
failed conclusively. An inconclusive candidate (timeout, infrastructure failure, flaky, unresolved)
leaves its level open; a pass below an open level is `FEASIBLE`, with the largest open level as the
upper bound and the incumbent's size as the lower bound. An inconclusive candidate on the pass's own
level opens nothing.

**Reason.** The previous implementation returned on the first pass and discarded the record of
inconclusive outcomes it had already collected, so a five-PR instance whose size-5 order timed out
and whose size-4 order passed reported `OPTIMAL` with bound 4. `docs/05-optimization.md` already
required the weaker claim ("a passing candidate is optimal only after all larger candidates are
conclusively excluded"); the sweep did not implement its own specification. `exhaustive_search` is
the reference the adaptive search is judged against, so the defect also hid the adaptive search's
own behaviour: both sides of the comparison were wrong in the same direction.

The same-level exception is not a concession: if a pass exists at size L, the question "can L+1 be
achieved" is answered by levels above L, which were already swept. A timeout on level L says
nothing about L+1.

**Cost.** A run containing any timeout now reports a gap where it used to report `OPTIMAL`. That is
the correct report, and it moves work to whoever declared the timeout: raising the verification
timeout or `attempts` is the way to close the level.

**Test.** `tests/review_regression/test_rco_01_exact_optimum.py` judges the sweep against
`tests/independent_oracle.py`, a table-driven oracle that never consults the optimizer. Judging the
reference against itself cannot detect a defect shared by both sides.

---

## ADR-015 — The matching bound is computed over the selectable set, to a fixpoint

**Decision.** `independent_set_upper_bound` first reduces the ids to a *selectable* set: ids not
excluded, minus any id whose declared dependency is not itself selectable, repeated until nothing
changes. Matching pairs are formed only inside that set. An excluded id and an id whose dependency
is absent from the universe both drop out. If a `must_include` member is absent from the universe,
the bound is 0.

**Reason.** The bound is subtracted from, so any over-subtraction is a soundness defect: it
certifies a value the true optimum can exceed. Two arithmetic errors did exactly that. Pairing a
selectable PR with an already-unselectable one subtracted the unselectable PR twice, so a three-PR
instance with one exclusion, one incompatibility and one dependency returned 0 while `{2}` was legal
and the optimum was 1. Propagating broken dependencies in a single pass meant a blocked PR did not
block its own dependents, and the result depended on the declaration order of the dependency list.

These are arithmetic failures, not relaxation choices: a weak bound is acceptable and documented, a
bound below an admissible selection is a false optimality claim.

**Cost.** The fixpoint loop is `O(|dependencies|)` per pass and terminates because the selectable
set only shrinks. The bound is slightly tighter on instances with dependency chains, which is safe:
removing a PR that genuinely cannot be selected lowers the bound toward the optimum rather than
below it.

**Test.** `tests/test_bound_soundness.py` compares the bound against a brute-force optimum computed
from a restatement of admissibility, over the counterexample the pack records in `COVERAGE.md`
(RCO-14's additional finding), a dependency-chain ordering case, an absent-support case, and 60
randomised relation sets.

---

## ADR-016 — Evidence identity is the whole verification contract, and an unpinned image is not reusable

**Decision.** A stored verdict is keyed on the complete contract that can change it: snapshot,
ordered candidate, ordering policy, verification policy, backend, gate commands, effective
environment, `attempts`, `timeout_seconds`, CPU and memory limits, network, image identity, and an
`EVIDENCE_SCHEMA_VERSION`. The search budget and the search deadline are excluded. Secret-named
environment variables appear in identity only as a hash of their value. A container backend without
a pinned digest is recorded as `reusable: false` and persists no verdict.

**Reason.** The digest omitted `attempts`, timeout and the resource limits, so a run with flaky
retries enabled and one without shared a cache key, and one with four CPUs shared a key with one
limited to half a CPU. `docs/06-runtime-state.md` had already required the full contract, and the
omissions were invisible because nothing compared two contracts field by field.

Three consequences follow, and each is a decision rather than an implementation detail:

- **Budget is not contract.** A resume exists to raise the budget, so a budget in the identity would
  make "run 12, then continue to 24" fail to find its own checkpoint. This is the same argument as
  ADR-013, applied to the evidence key rather than only the resume key.
- **A mutable tag cannot support reuse.** Two runs of `image:tag` produce the same key by
  construction, and inheriting a verdict about a different image is worse than re-verifying. The
  identity records the situation; refusing the read is what makes it safe.
- **A schema bump invalidates.** Rows written before the version column existed are stamped 0, which
  no read accepts. They are retained rather than deleted, so an auditor can see that a database
  predates the current contract.

**Cost.** More cache misses: a changed timeout or a changed memory limit now re-verifies. That is the
point — those inputs change what a verdict means. A container backend additionally needs either a
pinned `image_digest` or a working engine at run time, because an unresolved tag stops the run
instead of producing a verdict of unknown provenance.

**Test.** `tests/test_evidence_identity.py` (32 cases): each contract element parametrised over both
`PASS` and failure verdicts, budget and deadline shown not to change identity, secret values absent
from the identity, legacy rows unreadable, and the resolver pinned once per verifier with the
resolved reference appearing in the container argv.

### A note on the first attempt at ADR-016

The first version resolved a tag with `docker image inspect` alone and only ran locally, where the
image was already present. CI has a Docker engine but an empty image store, so three container tests
failed on a tag that `docker run` would have pulled without complaint. The resolver now inspects,
pulls on absence, and inspects again, which is the behaviour the run itself has always had.

The two container argv tests in `tests/test_runtime.py` were also reaching a daemon to answer a
question about command-line flags. They now declare a pinned digest, which is the documented way to
run without an engine.

---

## ADR-017 — A prefix failure is evidence about the requested order, and the candidate always says so

**Decision.** Under the `incremental` policy, `Evaluation.candidate` is always the ordered candidate
that was requested. A failing prefix is recorded separately as `failed_prefix` with
`failed_prefix_step`, and the tree and commit reported with the failure are the *prefix's*, not the
full integration's. `checked_evaluator` enforces the contract at both search entry points: an
evaluator that returns a different candidate than requested raises, rather than contributing
evidence.

**Reason.** The evaluator returned the prefix as `Evaluation.candidate` while the cache key was
built from the full requested order. Reproduced: request `(1,2,3)` with the prefix `(1,2)` failing
returned `candidate == ('1','2')`, so a verdict about `(1,2,3)` was stored and replayed as a verdict
about `(1,2)`.

That substitution is unsound in the direction that matters. The search records observations and
derives no-goods from them, and a no-good scoped to `(1,2)` asserts something about a set that was
never evaluated with that scope. The final integration's tree was reported alongside a verdict about
a prefix, so the result identity and the result were describing different states. `docs/06` already
required the exact requested order and the failing step to be distinguishable.

**Cost.** A prefix failure now reports the prefix's commit rather than the full integration head,
which changes what `result_sha` means for that case. `failed_prefix` is additional, so a consumer
reading only `candidate` gets the requested order and the substituted one is gone.

**Two structural fixes came with it**, both because the same mistake was available again:

- The evaluator wrapper rebuilt `Evaluation` by naming its fields, in three places. `dataclasses.replace`
  is used instead, so a field added later cannot vanish on the cache or fresh path. The wrapper test
  enumerates `Evaluation`'s fields and fails if any does not survive.
- `evaluation_from_dict` also named fields; it now carries `failed_prefix` and `failed_prefix_step`,
  defaulting to `()` and `None` for records written before they existed. An old record made no prefix
  claim, and `()` says exactly that.

There are two search entry points, not one. The first attempt at the guard sat inside the adaptive
closure only, and the exact sweep accepted a bogus verdict; moving it to `parallel_prefetch` left
the adaptive path unguarded. Each time the other path still passed. The wrapper is now applied to
the `evaluate` argument at the top of both `exhaustive_search` and `adaptive_search`, and the tests
assert the raise in both modes.

**Test.** `tests/test_prefix_identity.py` (10 cases): requested identity preserved, prefix tree
verified as the failing step's tree (`gamma` absent from it), cache and SQLite round-trip, no prefix
recorded on success, a different order of the same set getting its own key, and a mismatched
evaluator raising in exact and budgeted mode.

---

## ADR-018 — A conclusive failure requires positive, candidate-specific evidence

**Decision.** Classification fails closed. `MERGE_CONFLICT` is assigned only when Git's index
reports unmerged paths and the probe itself succeeded (`git diff --name-only --diff-filter=U`,
exit 0, non-empty output). A non-zero `git merge` without unmerged entries is an integration
error (`IntegrationStatus.ERROR` -> `INFRASTRUCTURE_FAILURE`), not a conflict. Both runner call
sites (`_evaluate_attempt` and `_fresh_verification`) read the typed status rather than "not ok".

`StepResult` records *how* a step ended rather than encoding it in the exit code:

- `timed_out` — the verifier's own timeout fired. A command that returns 124 is an ordinary
  failing test, which it could not be when 124 was the timeout sentinel.
- `start_failed` — the step never ran (an OSError, or the container provisioning heuristic).
- `signalled` — a negative exit code, i.e. a signal removed the process.

Reserved statuses are classified without free-text matching (`ambiguous_exit`): 126/127 on both
backends (command cannot be invoked / not found); 125 only on the container backend (engine
error — a local gate is free to return 125); and 137/143, which are 128 + SIGKILL/SIGTERM, as
`UNRESOLVED`. No free-text heuristic creates a conclusive failure; `_actionable_stderr` can only
downgrade a container failure to inconclusive.

**Reason.** `_evaluate_attempt` mapped every non-zero `git merge` to `MERGE_CONFLICT`, one of
the three outcomes allowed to inform a proof. Reproduced with `git merge` returning 128 and
`fatal: bad object HEAD`: `outcome == MERGE_CONFLICT`, `conclusive_failure == True`, so a missing
object or a rejected hook became certified infeasibility. `verification` treated exit 124 as
`TIMEOUT` (so `exit 124` was a timeout) and a negative return code as `TEST_FAILURE` (so a killed
gate was a failing test). Four defects, all the same shape as RCO-01: a conclusive label derived
from something that proves nothing.

**Exit 124.** The verifier's timeout is now its own state. A gate invoking a test runner that
chose 124 for itself is a failing test; changing the exit code was the only way to tell them
apart, because a command is free to return any small number.

**Exit 137 is ambiguous, and the report says so.** OOM is one of several ways to be killed by
SIGKILL. On the container backend `--rm` removes the container, so `docker inspect
.State.OOMKilled` cannot answer afterwards; on the local backend a host OOM-kill and an external
kill look the same. The outcome is `UNRESOLVED` with a detail stating that OOM and external
kill are indistinguishable, rather than guessing OOM.

**Compatibility.**

- `IntegrationResult.ok` is now a property of `IntegrationStatus`; it was a required field, so a
  caller constructing one directly must pass `status` instead. All constructions are internal.
- `StepResult` gains `timed_out` and `start_failed` (default `False`, additive); the timeout
  step's `exit_code` is now `None` instead of the synthetic `124`.
- `EVIDENCE_SCHEMA_VERSION` is 3. The meaning of a stored verdict changed: an old row with
  `exit_code: 124` recorded a timeout under the old convention, and reading it with
  `timed_out=False` would reinterpret it as `TEST_FAILURE`. Bumping the version invalidates
  every older row rather than reinterpreting it, as ADR-016 requires.
- The fresh-verification path also reads the typed status, so a non-conflict merge error there
  is `INFRASTRUCTURE_FAILURE` and carries the integration's own diagnostic.

**Pack test incompatibility.** The pack's `test_ambiguous_engine_exit_is_not_certifying`
configures `"image": "example:tag"` with no digest. Under ADR-016 that unpinned tag is resolved
before any gate runs, and with `subprocess.run` mocked to return an engine exit the resolution
pull fails and raises `BackendUnavailable`. That is the RCO-02 behaviour working as designed; the
pack test predates or conflicts with it. Our tests pin `image_digest`, which is the documented
way to run without an engine.

**Test.** `tests/test_failure_classification.py` (35 cases): real conflict conclusive with paths;
six non-conflict merge errors inconclusive; raw return code kept; exit 124 a test failure;
negative return codes inconclusive; 125/126/127/137/143 classified with 125 backend-specific;
137 detail states the OOM ambiguity; ordinary exit 1 and container exit 3 still conclusive;
provisioning stderr only downgrades; free text never certifies; an infrastructure failure on the
true optimum leaves `upper_bound` at 3 rather than lowering it; inconclusive observations leave
the certified bound at K with zero constraints; a gate that cannot start is infrastructure with
the OSError kept; a timed-out step records `timed_out=True` and `exit_code=None`; the new step
fields survive serialisation; an old row with `exit_code: 124` is refused on read by the schema
gate rather than reinterpreted; and a failed fresh re-verification reports its outcome and
detail alongside `verified: false`.

---

## ADR-019 — Provisioning is not a verdict: PASS requires an acceptance gate

**Decision.** `VerificationConfig.has_gates` asks whether an *acceptance* gate is declared: at
least one command under `build` or `test`. `setup` provisions the environment and does not count.
The three states are distinct:

| declared | `has_gates` | `coverage_level` | outcome |
| --- | --- | --- | --- |
| `build` and/or `test` | true | `tested` if `test` else `build-verified` | gates decide |
| `setup` only | false | `none` | `UNRESOLVED`, with a message naming `build`/`test` |
| nothing | false | `none` | `UNRESOLVED` |

`verify` refuses a setup-only configuration before any command runs, `inspect_repository` reports
it as blocking (`"only verification.setup is configured: ... not an acceptance gate"`), and
`run_optimize` produces no verified candidate and exports no ref. A build-only configuration is
a passing configuration, reported with `coverage_level: "build-verified"` and `tested: false`,
so the report cannot be read as "tested". `has_any_commands` answers the separate question of
whether anything will execute.

Whitespace-only or empty commands are rejected by a field validator on `setup`, `build` and
`test`; a command that executes nothing would otherwise read as a passed gate.

**Reporting.** `base_verification` and `release_candidate` carry `coverage` (which of
`setup`/`build`/`test` actually executed, derived from recorded steps rather than from the
configuration) and `coverage_level`. `rco inspect` has a `gates` block with the declared
booleans, `acceptance` and `coverage_level`, and its text output shows `gates : setup; coverage
none`. `rco inspect --json` and the report agree on readiness because both read the same
`has_gates`.

**Reason.** `has_gates` was `bool(setup or build or test)`, so `{"setup": ["true"]}` reported
PASS: a provisioning step that exited 0 became a "verified" release candidate with nothing
asserted about it. The same defect reached `inspect` ("ready: yes") and the export path.

**Compatibility.** A configuration that listed its acceptance command under `setup` now reports
`UNRESOLVED` and blocks inspection. The migration is to move that command to `build` (the code
compiles) or `test` (behaviour is asserted), which the blocking message and the
`UNRESOLVED` detail both name. A configuration that names the same command in both `setup` and
`build`/`test` continues to work unchanged. `inspect --json` gains the `gates` block; existing
keys are unchanged. Report JSON gains `coverage`/`coverage_level` on `base_verification`, and on
a verified `release_candidate` also `tested`.

**Test.** `tests/test_gate_semantics.py` (17 cases): setup-only `UNRESOLVED`, no-gates
`UNRESOLVED`, setup-only blocks inspection and names the migration, setup-only end-to-end
produces no RC and no exported ref; build-only `build-verified` with test coverage absent, and
test-only `tested`; all three categories recorded; base verification carries coverage; execution
order setup -> build -> test with first-failure short circuit; whitespace and blank-in-list
rejected for each category; inspect and report agree; text output names gates and coverage. The
pack's `test_rco_10_gates.py` also passes (8 cases).

---

## ADR-020 — One ledger reserves every evaluation before it is submitted

**Decision.** Every search path reserves one *logical* evaluation from a single
`BudgetLedger` before the evaluator is called: the whole-set probe, `evaluate_subset`,
`greedy_prefix_search`, `delta_debug`, the solver proposal, seeded random subsets,
repair-by-inclusion, and the cardinality levels of `exhaustive_search` (including
`parallel_prefetch` batches). The ledger is created once per search and shared; nothing
increments `result.evaluations` itself any more.

The ledger owns five quantities that were previously conflated or missing:

| field | meaning |
| --- | --- |
| `logical` | reservations -- every attempted ordered candidate, **including cache hits and checkpoint replays** (the budgeted quantity) |
| `physical` | calls that actually executed the evaluator |
| `cache_hits` | outcomes answered from the persisted evidence cache |
| `replays` | outcomes answered from a checkpoint |
| `remaining()` / `exhausted()` | what can still be reserved, and whether a budget or deadline stopped it |

A reservation is refused when the budget is spent **or** the deadline fires. `reserve_batch`
truncates a batch to the remaining slots before submitting anything. A batch that was already
submitted is allowed to finish (bounded in-flight completion): neither the budget nor the clock
can stop a call that has started, and the results returned are the ones that were granted.
Unvisited candidates are never recorded as failures.

`SearchResult` gains `physical_evaluations` and `deadline_reached`, and `adopt(evaluation)`
records a verified incumbent only when it is *larger* than the current one, updating the lower
bound in the same step.

**Exact mode honours the budget and the deadline.** `exhaustive_search` takes `deadline` and
reads `optimization.max_evaluations`. A level truncated by the budget, or a sweep stopped
between levels, leaves `interrupted_size` open: a pass below it is `FEASIBLE` with `upper_bound
= interrupted_size`, never `OPTIMAL`; with no pass the result is `UNKNOWN`, `upper_bound = n`
and `exhausted = True`. Exact mode still takes no `progress` object, so it writes no checkpoint
(unchanged limit in `docs/15-checkpointed-resume.md`); the runner now explicitly clears any
checkpoint for an exact-mode run rather than leaving one a resume cannot use.

**The smaller-pass replacement bug.** `adaptive_search` adopted a greedy incumbent without
setting `result.lower_bound` (it was set only at the end), so the random stage sampled subsets
against size 0, and the random/repair stages compared `size > result.lower_bound` against that
stale value. With seed 108 on a six-PR family where greedy reaches 5 and `{1,6}` passes, a
size-2 random pass replaced the size-5 incumbent and the reported lower bound dropped to 2.
`adopt` makes that impossible: an incumbent is replaced only by a strictly larger one, and the
lower bound moves with it. Reproduced before the fix (`lower_bound == 2`, selected `('1','6')`)
and tested.

**Report.** `accounting.candidate_evaluations` is now the logical count from the search
(including cache hits and replays), `accounting.physical_evaluations` the executed count,
`accounting.replayed` the checkpoint count. Previously `candidate_evaluations` came from the
evaluator's physical counter, so the two concepts shared a name. `search` gains
`evaluation_budget`, `evaluations_spent` and `deadline_reached`. The Markdown evaluation row
reads `N logical (physical P, cache hits C, replayed R)`. `--max-evaluations` below 1 is
rejected with a `RunError` (exit 2) instead of being ignored (`if override:` treated 0 as
absent).

**Measured change.** Interactions fixture, `mode: budgeted`, `ordering: canonical`, `workers: 1`:

| run | logical | physical | cache | replayed | status | selected |
| --- | --- | --- | --- | --- | --- | --- |
| budget 12 | 12 | 9 | 3 | 0 | `BUDGET_EXHAUSTED` | `1, 3` |
| budget 12 then resume to 24 | 24 | 5 | 7 | 12 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` |
| uninterrupted 24 | 24 | 14 | 10 | 0 | `BUDGET_EXHAUSTED` | `1, 3, 9, 10` |

Budget 12 used to spend 14. Resume equivalence still holds (selected set, status and logical
count agree), and the replayed run executes 5 physical evaluations against 14.

The demo table changes because `adopt` keeps the greedy lower bound: `incremental + canonical`
is now `OPTIMAL` at 3 with 30 certified constraints (was `FEASIBLE` bound 5). Confirmed
independently by `exhaustive_search` on the same snapshot, which returns `OPTIMAL` at 3 in 42
evaluations. The other four rows keep their status and selected set with fewer evaluations.

**Compatibility.** `greedy_prefix_search`, `delta_debug`, `evaluate_subset` and
`parallel_prefetch` accept an optional `ledger`; a bare call constructs one with no limit, so
existing direct callers keep working and still report `evaluations`/`cache_hits` correctly.
`search` passes `deadline` to `exhaustive_search` under `mode: exact`. `exhausted` remains
budget-only, so a deadline stop is still not resumable. No schema bump: the stored evidence
identity, cache key and checkpoint observation format are unchanged; only counters and status
labels changed.

**Test.** `tests/test_budget_ledger.py` (50 cases): ledger reservation, batch truncation and
the four counter classes; budgets 1/2/3/7 over canonical and permutation, exact and budgeted,
with a solver enabled (`len(oracle.calls) == physical <= logical <= budget`); greedy,
delta-debug, random and repair stopping at the budget; a deadline crossing inside a nested loop
stops submissions and leaves `deadline_reached=True`, `exhausted=False`; a batch larger than
the remaining slots submits only the granted candidates; exact mode stopped at budget returns a
partial bound and never false OPTIMAL; an unvisited order is not a failure; the smaller-pass
replacement is prevented; cache hits and replays are counted separately and sum to logical;
the exact-mode budget stop writes no checkpoint; `--max-evaluations 0` is rejected. The pack's
`test_rco_12_budget.py` passes in full (20 cases) against this implementation; 19 of its 20
failed on the pre-fix tree.


---

## ADR-021 — Search and final verification are one evaluation pipeline

**Decision.** `evaluate_candidate` is the only implementation of "integrate and verify one ordered
candidate". It takes the requested order, pinned snapshot, verification policy, attempt count and a
`WorktreeAllocator`, integrates from the pinned base, and under `incremental` verifies every
intermediate prefix in order before the final state in *every* attempt (`final` verifies only the
final state). Differing outcomes across attempts are `FLAKY`. The classification rules from
ADR-018 and the prefix identity from ADR-017 live in one place, `_evaluate_attempt`.

`CandidateEvaluator._evaluate_fresh` calls the pipeline and keeps its cache wrapper; final
verification (`_fresh_verification`) calls the pipeline directly and holds no store reference, so a
cached verdict is bypassed by construction. `_fresh_verification` stays a separate function so it
remains the monkeypatch seam tests use, and each path gets its own allocator namespace
(`fresh-cand-NNNNN` versus `cand-NNNNN` / `prefix-NNNNN`) so retained worktrees never collide.

**Fresh PASS must be exportable and reproducible.** A PASS without a resolvable commit and tree is
`UNRESOLVED`. When the searched candidate's integration tree is known (`Evaluation.tree_sha`), a
fresh PASS whose tree differs is `UNRESOLVED` with both trees in the detail; the run reports the
candidate as unverified and exports nothing. A different tree means the verified commit is not the
commit the search tested.

**Reason.** `_fresh_verification` re-implemented integration and gate execution and verified only
the final state. Under `incremental` the export gate was weaker than the search: a candidate whose
prefix failed during search could pass the fresh check on the final state alone (reproduced with a
spy verifier: fresh saw `[3, 3]` instead of `[1, 2, 3, 1, 2, 3]`, and a failing prefix returned
`PASS`). The second implementation had already had to be patched separately for `attempts` and the
typed merge status from ADR-018, which is how the drift shows.

**Compatibility.** `Evaluation` shape unchanged. Worktree directory names gain their kind
(`cand-00001`, `prefix-00001`, `fresh-cand-00001`); nothing in the public contract depends on the
names, and `retain_worktree` still keeps them. The fresh-path note when verification fails reads
"fresh re-verification did not pass (outcome X)" rather than claiming a cached PASS was not
reproduced. No schema bump: evidence identity and cache key are unchanged.

**Test.** `tests/test_evaluation_pipeline.py` (17 cases): fresh verifies `[3,3]` under final and
`[1,2,3,1,2,3]` under incremental across two attempts; fresh and search classify one candidate
identically on outcome, prefix, tree, commit and merge states; a failing fresh prefix is a failure
even when the final state would pass and blocks the export end to end while search was `OPTIMAL`; a
cached PASS is not substituted (fresh paths named `fresh-*`, created from the base SHA, while the
search reports cache hits); a failed fresh check with a cached PASS still fails; a differing tree
is `UNRESOLVED` and blocks export; healthy runs agree on tree and commit; disagreeing fresh
attempts are `FLAKY` and never export; a PASS without commit/tree is `UNRESOLVED`; allocator paths
are unique and the two paths do not share directories. The pack's `test_rco_05_fresh.py` passes
4/4 (2 failed on the pre-fix tree).


---

## ADR-022 — Base verification is the candidate pipeline with the empty order

**Decision.** `verify_base` calls `evaluate_candidate` with `order=()` instead of running
`verifier.verify` once. Base and candidate are the same question ("does this tree pass the
declared gates every time?"), so the base gets the same semantics: a fresh worktree from the
pinned base per declared attempt, the same gate commands and classification, and the same attempt
aggregation. A disagreement across attempts is `FLAKY`; all-timeout is `TIMEOUT`; all-failure is
that failure. Only `PASS` starts search; every other outcome blocks optimisation and exports
nothing. Repair mode is still not implemented.

`Evaluation` gains `attempt_outcomes: tuple[str, ...]` (the per-attempt outcome strings, in order),
recorded on both the candidate path (including `FLAKY`, whose detail now lists the same tuple) and
the base path. `build_report` publishes `base_verification.attempts` and
`base_verification.attempt_outcomes`. `FLAKY` evaluations also keep `tree_sha`/`result_sha` from
the last attempt when one was resolved (the candidate path already supplied both from the
integration), so a reader can still tell which tree was being checked.

**Reason.** `verify_base` called `verifier.verify` once and ignored `verification.attempts`. With
`attempts: 3` and scripted `PASS, TEST_FAILURE, PASS` the package still started an optimisation
from a base that did not reproduce its own verdict; the same nondeterminism on a candidate was
classified `FLAKY`. The pack's `test_rco_06_base.py` failed 5 of 6 on `main`.

**Compatibility.** `Evaluation` shape gains one additive field with default `()`, and
`evaluation_from_dict` defaults it to `()` for records written before it existed (an old record
made no per-attempt claim). `base_verification` gains `attempts` and `attempt_outcomes`; existing
keys are unchanged. Base worktrees are named `base-cand-NNNNN` and use the pipeline allocator;
`retain_worktree` does not retain base worktrees (each attempt is disposable). No schema bump:
the cache key and evidence identity are unchanged.

**Test.** `tests/test_base_attempts.py` (16 cases): PASS/PASS/PASS, PASS/TEST_FAILURE/PASS ->
FLAKY, all TIMEOUT -> TIMEOUT, all TEST_FAILURE -> TEST_FAILURE, single PASS, each with the
recorded `attempt_outcomes`; every attempt gets a distinct disposable worktree with none left
behind and no leaked writes between attempts; a flaky base never calls `search` and exports
nothing; all-timeout, all-test-failure and all-build-failure bases never start search; a passing
base runs every attempt and searches once; `attempts: 1` runs once; `attempt_outcomes` round-trips
through `Evaluation.to_dict`/`evaluation_from_dict` and an old record claims `()`; a FLAKY
candidate records its attempt outcomes too. The pack's `test_rco_06_base.py` passes 6/6 (5 failed
on `main`).


---

## ADR-023 — Final verification walks a ranked witness shortlist and quarantines contradicted evidence

**Decision.** Search records every distinct passing ordered candidate it observes (`SearchResult.witnesses`), not only the adopted incumbent. Final independent verification walks that shortlist ranked by cardinality descending and canonical order as an explicit stable tie-break, within `verification.final_verification_budget` (default 5), a budget separate from the search budget and excluded from `resume_digest` and `evidence_identity`.

A non-PASS fresh recheck of a candidate that passed during search is a contradiction, not a proven failure: the cached PASS is quarantined in the SQLite store (`quarantine` table), `Store.get_evaluation` refuses to return it and `Store.put_evaluation` refuses to overwrite it, and the next shortlisted candidate is tried. The report records `search.original` (the search verdict before final verification) separately from `final_verification` (budget, attempts with outcomes, contradicted orders, quarantine lifted, fallback flag, verified, selected) and from the returned result. A surviving freshly verified candidate replaces the incumbent; its cardinality is the lower bound and `OPTIMAL` survives only if that still meets the certified upper bound. If no candidate reproduces, no RC is exported, the lower bound is 0, and the status is `UNKNOWN`; a later invocation evaluates a quarantined candidate physically again and lifts the quarantine only on a fresh PASS.

**Reason.** Final verification checked only the single incumbent and stopped when it failed, even when other search-verified candidates existed. Contradicted cached PASS values stayed in the evidence cache and could be replayed as certifying evidence. With the pack's `test_rco_07_fallback.py`, exact search over a three-PR repo found three passing pairs, the first fresh check returned FLAKY, and the run reported no RC; both pack tests failed on `main`.

**Compatibility.** `Evaluation` and cache keys are unchanged. `VerificationConfig` gains `final_verification_budget` (additive, default 5). Reports gain `final_verification`, `search.original` and markdown gains a `## Final verification` section. `Store.put_evaluation` now returns a bool; existing callers ignore the return. A `SearchResult` built directly without `witnesses` still falls back to the incumbent. No evidence schema bump: the quarantine is per cache key and is consulted at read/write time.

**Test.** `tests/test_fresh_recovery.py` (13 cases): fallback to the next witness with revised IDs/LB and separate original search verdict; reproducible equal-cardinality ordering; deterministic shortlist ranking; exact and adaptive search recording all passing witnesses; all fresh failures exporting nothing with LB 0 and UNKNOWN; smaller fallback downgrading OPTIMAL to FEASIBLE; quarantine visible in the store, refused writes, physical re-evaluation on the next invocation and lift on a fresh PASS; a contradictory recheck not converted to a proven failure; explicit final-budget exhaustion with no export; final budget changing neither evidence identity nor resume digest; coherent selected IDs/SHA/verified flag; healthy run with one final attempt and no fallback. The pack's `test_rco_07_fallback.py` passes 2/2 (both failed on `main`).


---

## ADR-024 — Trust boundary, allowlisted environment and safe Git plumbing (RCO-08)

**Decision.** Local execution is trusted-only. A remote provider snapshot (`github`) is untrusted
pull-request code: `verification.backend: local` refuses it before any gate runs unless
`verification.allow_untrusted_local: true` is set (the container backend is the isolated option).
The refusal is reported by `rco inspect` as a blocking finding and as an actionable `RunError` by
`rco optimize`/`verify`, before snapshot execution starts.

Candidate processes run under an allowlisted environment: only `PATH`, `LANG`, `LC_ALL`,
`LC_CTYPE`, `LC_TIME` and `TZ` are inherited; provider tokens, SSH agents, cloud credentials,
container daemon sockets and `HOME` are dropped. Declared `verification.env` is added on top; in
untrusted mode secret-named values (the existing `SECRET_ENV_MARKERS` list) are refused outright
and their values are redacted from log tails. The container engine process itself runs with its
own small allowlist (`PATH`, `DOCKER_HOST`, `DOCKER_CONFIG`, `TMPDIR`).

The container argv adds `--read-only` with a `noexec,nosuid,nodev` `/tmp` tmpfs, keeps `--network
none` (unless declared), `--cap-drop ALL`, `no-new-privileges`, `--pids-limit`, `--memory`,
`--cpus`, and a non-root `--user` (the host uid/gid, or `65534:65534` when the host is root). No
sockets, home directories or other host paths are mounted. The image reference is resolved once
in `_run_container_step` before execution; inspecting the argv formats the declared reference and
does not require an engine.

Git plumbing runs with `core.hooksPath=/dev/null`, `core.fsmonitor=false`, an empty
`credential.helper`, `core.pager=cat`, `GIT_CONFIG_GLOBAL=/dev/null` and `GIT_CONFIG_NOSYSTEM=1`,
and scrubs ambient `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_CONFIG_*` redirections. Host
hooks, fsmonitor commands and credentials in a user's global config therefore cannot execute or
leak while RCO integrates or checks out candidate trees.

**Reason.** `_base_env` returned `{**os.environ}`, so a GitHub-sourced PR's build/test gate
inherited every credential in the operator or CI shell. `_container_argv` omitted
`no-new-privileges`, resource limits, non-root fallback for root hosts and any tmpfs. `run_git`
inherited user Git configuration, so a repository `core.hooksPath` with a `post-checkout` hook
executed on the host during `git worktree add`. The pack's `test_rco_08_security.py` failed 8 of
8: five ambient-secret cases, container argv, host hook, and remote-local refusal.

**Compatibility.** `VerificationConfig` gains `allow_untrusted_local: false`. Provider tests that
drive the local backend over a fixture remote now opt in explicitly. `EVIDENCE_SCHEMA_VERSION` is
bumped to 4 because identity now includes `runtime_env` (the allowlisted ambient environment, also
part of `resume_digest`), so old records are not reinterpreted under the new contract.
`repository.provider == "local"` workflows (the default) are unchanged. No new dependency, no new
backend.

**Limitations (documented threat model).** Ordinary Docker/Podman isolation is not a hardened
hostile-code boundary: a kernel/engine escape or a mounted writable worktree leaves the host and
other containers reachable. Gate commands are host-approved, but the tests they run can be
modified by a PR; an external, PR-independent test suite is the only defence against a PR that
deletes or weakens tests. `allow_untrusted_local` deliberately restores host execution with the
allowlisted environment and safe Git plumbing; it does not sandbox the process, filesystem or
network. Disposable storage per worktree, `retain_worktree` and the parent output directory remain
host-writable. The engine's own daemon socket is reachable by the engine process, not by the
candidate container.

**Test.** `tests/test_execution_hardening.py` (19 cases): seven ambient secret variables,
allowlist (drops `HOME`, `PYTHONPATH`, unlisted variables and secrets while keeping declared and
allowed values), secret redaction in logs, remote+local refusal before any gate with no report,
trusted opt-in, refusal of secret-named configured env in untrusted mode, direct `Verifier`
refusal, `inspect` blocking/finding, hardened container argv (limits, non-root, tmpfs, read-only,
only the worktree mounted, no secret/token/socket/home), root host never maps to root in the
container, engine process environment allowlist, host hook/fsmonitor/global-config non-execution,
and global-config isolation of Git plumbing. The pack's `test_rco_08_security.py` passes 8/8 (8
failed on `main`).

---

## ADR-025 — A deterministic PR interaction graph informs ordering and diagnostics, never the proof

**Decision.** A new `rco.interaction` module builds a sparse, deterministic interaction graph over
the snapshot's canonical PR ids. Files are normalised (forward slashes, no `./` or redundant
separators) and inverted into a path -> PR index, so only PR pairs sharing an indexed path become
edges; file fanout (`MAX_FILE_FANOUT`, default 32) and total edge count (`MAX_EDGES`, default
20 000) are capped and every truncation is recorded on the graph and in its summary. Edge kinds
are `shared_file`, `shared_build_file`, `shared_hunk`, `stacked` and `duplicate_patch`, each with a
weight, `source`, `confidence: heuristic` and provenance (paths, hunks, patch id or
ancestor/descendant). For a pair the strongest observed kind names the edge and the provenance
lists the contributing files.

When the snapshot's repository is materialised and the queue is within `MAX_GIT_HINT_PRS`
(100), the graph additionally reads `git diff --unified=0 --no-renames` hunks, binary paths via
`--numstat`, `git patch-id --stable` identity and `base..head` ancestry. Unknown facts are
explicit in `unknown` per PR: missing `changed_files`, binary files (no parseable hunks), and
unavailable patch/ancestry hints on synthetic or oversized snapshots. Renames are left to Git's
reported paths; duplicate-patch identity is a hint, never semantic equivalence, and supersession
is not inferred as a separate relation kind. Stacked ancestry is distinguished from identical head
commits, which are duplicate patches.

`_baseline_orders`' `low-overlap` now ranks by the graph's actual overlap -- distinct neighbours,
then summed strongest incident weight, then canonical order -- preserving `fifo` and `small-diff`
unchanged; `stacked-order` is added when ancestry edges exist. `adaptive_search` builds the graph
once, publishes `SearchResult.interaction_graph` and `report["search"]["interaction_graph"]`
(`heuristic: true`), and passes it to the baseline orders. Graph edges never enter declared
relations, proofs, pruning or the certified bound, and no PR is automatically excluded, including
a duplicate patch.

**Reason.** `low-overlap` sorted by `len(changed_files)`, so a PR touching ten unrelated files
ranked behind two PRs editing the same one file -- the heuristic measured diff size, not overlap.
The pack's `test_rco_19_overlap.py` failed 1 of 2 on `main` (`('2', '3', '1')` ranked PR 1 last).

**Compatibility.** `_baseline_orders` gains an optional `graph` keyword and identical output for
`fifo`/`small-diff`; `stacked-order` appears only with observed ancestry. `SearchResult` gains
`interaction_graph` (default `{}`), and reports gain `search.interaction_graph`. No evidence
schema change: the graph is heuristic and never part of a cache key or proof. Large queues fall
back to path-only hints rather than spawning per-PR Git batches.

**Test.** `tests/test_interaction_graph.py` (20 cases): actual-degree ranking with documented
canonical tie-break, stable ranking, disjoint paths, missing metadata, typed build-file edges and
provenance, path normalisation, overlapping versus disjoint hunks in a real Git fixture,
header-looking hunk content, binary and rename handling, duplicate heads versus stacked ancestry,
no automatic removal, overlapping passing pair and rescued triple still found with graph edges
present, heuristic edges absent from proofs, 400-PR sparse input, fanout/edge caps, stacked order
and neighbourhood hints, and published diagnostics. The pack's `test_rco_19_overlap.py` passes
2/2 (1 failed on `main`).
