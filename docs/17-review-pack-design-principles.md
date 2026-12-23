# Design principles extracted from the 2026-12-20 review pack

The pack is 23 corrective issues about specific defects. Read together, they keep making the same
eight demands. This document records those demands, which issues drive each, and what each implies
for this codebase. It exists so a later milestone does not re-derive them from 23 separate files,
and so a new feature can be checked against the principles before it is built rather than after
review.

Per-issue mechanics and current status live in [`16-review-pack-backlog.md`](16-review-pack-backlog.md).
This document is the design layer above it.

---

## 1. Evidence is identified by everything that could change it, and never reinterpreted

**Driven by** RCO-02, RCO-03, RCO-13, RCO-16.

A verdict is only reusable for the exact situation that produced it. The identity of a verification
result is a tuple: snapshot, ordered PR ids, policy, gate commands, the *effective* environment after
allowlisting, attempts, timeout, resources, network, runtime and backend version, and the evidence
schema version. Changing any element makes it a different question.

Three corollaries the pack states explicitly:

- **Resolve mutable references before lookup.** A container tag is not an identity; resolve to an
  immutable digest, then execute that digest. Resolving after the lookup lets you verify one image
  and report on another.
- **Version the record and invalidate, never migrate by guess.** A schema bump invalidates old
  records. Reading an old record under new semantics is how a wrong answer becomes a cached one.
- **Identity is not the whole configuration.** Budget and deadline decide *how far* a search goes,
  not *what* it computes, so they are excluded from resume identity and recorded inside the
  checkpoint. Gate timeout is a different quantity from search deadline and belongs in evidence
  identity, because it changes what a timeout means.

**Implication here.** `environment_digest` currently omits attempts, timeout and resources (RCO-02),
so two runs with different environments share a cache key. The principle says the digest is the
union of everything the verification depends on, minus only the axes explicitly argued to be
orthogonal — and that argument has to be written down, not assumed.

## 2. "Cannot tell" is a first-class outcome, distinct from "no"

**Driven by** RCO-04, RCO-06, RCO-07, RCO-09, RCO-10.

Every issue that touches classification insists on three buckets, never two: *passed*, *failed
conclusively*, and *unknown*. An unmerged index is conflict evidence; a missing object, a permission
error, a disk failure, a killed process, or an ambiguous diagnostic is not. Timeout is not exit 124
by coincidence, it is its own state. OOM is not exit 137 without engine metadata, and where the
engine cannot say, the ambiguity is documented rather than resolved by assumption.

The recurring failure mode the pack targets is **collapsing unknown into failure**, because a
conclusive failure is a licence to prove something and an unknown is not. Free-text matching may
inform a human; it may never create conclusive evidence.

**Implication here.** `_evaluate_attempt` maps any non-zero `git merge` to `MERGE_CONFLICT` (RCO-04).
Under this principle a merge failure is classified only from positive evidence, and the default when
classification is impossible is unresolved. The property that matters is not "fewer failures" but
"no failure that was not proven".

## 3. Separate the counters that mean different things

**Driven by** RCO-12, RCO-15, RCO-16.

Every quantity the pack asks for splits into two quantities that a naive implementation conflates:

| Conflated | Split into |
| --- | --- |
| evaluations | logical evaluations, physical executions, gate attempts |
| cache | cache hits, replays, fresh executions |
| budget | reserved, spent, remaining |
| time | wall clock, CPU |
| concurrency | worker cap, peak concurrency, utilisation |

The reason is always the same: reporting the sum presents work not done as work done, and budget
enforcement that counts the wrong quantity either overspends or under-uses. **Reserve before
submitting**, check at every loop head including nested loops and batches, and never treat an
unvisited candidate as a failure.

**Implication here.** Checkpointed resume publishes `replayed` and `executed` separately, and the
budget ledger (ADR-020) is what closed the open case: one ledger reserves a logical evaluation
before every submission across every search path and reports logical, physical, cache and replay
counts separately. A budget is enforced by where the reservation happens, not by clamping at the
end.

## 4. Evidence is scoped to an exact assignment, and scope is part of the evidence

**Driven by** RCO-03, RCO-14, RCO-17, RCO-18, RCO-19.

A conclusive failure is evidence about *the exact ordered candidate that was evaluated*. It is not
evidence about its subsets, its supersets, its reorderings, or its set. The pack's own words: "a
separate prefix fact may be used only with its exact ordered scope." A no-good over a set is legal
only when every admissible order in the declared proof space was conclusively evaluated — otherwise
it is a heuristic exclusion, recorded separately and never fed to the certified model.

Two structural rules follow:

- **Heuristic edges never become certified incompatibility.** The interaction graph (file overlap,
  ancestry, patch identity) proposes orders and explains ranking. It may not prune a feasible
  superset or constrain the bound.
- **The objective is not silently changed.** Duplicate-patch detection is not semantic equivalence,
  and a detected duplicate is reported, not auto-excluded, unless an explicit policy says so.

**Implication here.** `_evaluate_attempt` returns the prefix as `Evaluation.candidate` on prefix
failure while the cache key was built from the full order (RCO-03). Under this principle the
requested order is always `Evaluation.candidate`; the failed prefix is a separate field carrying its
own tree and failed step. The cache key and the candidate must name the same thing, or the cache
starts answering a question nobody asked. For the interaction graph (RCO-19), the same rule makes
`low-overlap` rank by actual shared-path/hunk/ancestry degree instead of file count, keeps
`duplicate_patch` a hint rather than semantic equivalence, and keeps every graph edge out of the
declared relations, proofs and certified bound (ADR-025).

## 5. One pipeline, several callers with different trust

**Driven by** RCO-05, RCO-06, RCO-07, RCO-16.

Search, base verification and final re-verification are the same operation at different trust levels.
They must share the pipeline — requested order, snapshot, policy, attempts, unique worktree — or the
semantics drift until a candidate passes the final check by a path the search never tested.

Where they differ, they differ explicitly:

- Final verification **bypasses every cache and every merge-state shortcut** and rebuilds from the
  pinned base. A cached verdict cannot gate an export.
- Final verification has its own budget, separate from the search budget.
- A contradiction found during final verification **quarantines** the earlier evidence and downgrades
  the optimality claim. One contradictory recheck is not a proven failure; it is unresolved.
- Base verification honours the same attempt aggregation as candidates, and a base that does not pass
  every attempt blocks optimisation. There is no repair mode.

**Implication here.** `_fresh_verification` re-integrated from base but verified only the final
state, so under `incremental` the export gate was weaker than the search; it is now a thin wrapper
over the same `evaluate_candidate` pipeline search uses, with an explicit tree-agreement check and
a separate allocator namespace (RCO-05, ADR-021). `verify_base` was the same
defect in one more place -- a single unchecked `verify` call that ignored `verification.attempts`
-- and is now `evaluate_candidate` with the empty order, so the base runs the same attempt
aggregation as a candidate (RCO-06, ADR-022), and the shortlist is what gives final verification its
own budget and makes a failed fresh check fall through to the next verified witness rather than
stopping (RCO-07, ADR-023).

## 6. The trust boundary is declared, and untrusted work is opt-in

**Driven by** RCO-08, RCO-09, RCO-10.

Local execution assumes trusted PRs. Running untrusted PR code on the host requires an explicit
opt-in and a declared boundary: allowlisted environment, no credential propagation (provider tokens,
SSH agents, cloud credentials, Docker socket, credential helpers), disposable storage, no writable
host mounts, non-root, dropped capabilities, no-new-privileges, resource limits, network off.

The pack is careful about the limit of that claim: containers are not a hostile-code boundary, gate
commands are host-approved but the tests they run can be modified by the PR, and both facts are
documented rather than implied away. Secrets are hashed in evidence and redacted in logs.

**Implication here.** `_base_env` returned `{**os.environ}`, so candidate code saw the full host
environment (RCO-08) — including any token present in the CI or operator shell. This landed with
the explicit trust boundary: remote provider snapshots are refused on the local backend unless
`verification.allow_untrusted_local: true` is set, the candidate environment is allowlisted and
secret-named values are redacted, containers add read-only root/`no-new-privileges`/non-root and
tmpfs limits, and Git plumbing disables host hooks, fsmonitor and credential helpers. The
limitations are stated in `docs/04-verification.md` and ADR-024: containers are not a hostile-code
boundary and tests can be modified by the PR.

## 7. Own what you spawn, name it uniquely, and clean it up

**Driven by** RCO-09, RCO-15, RCO-16.

Every process, container, worktree and ref is owned by exactly one run/worker/attempt and named so
that ownership is provable. Timeout and cancellation terminate the owned thing with a bounded grace
period, reaping children, and preserve the original outcome rather than overwriting it with a
cleanup error. Cleanup never touches another worker's resource. Logs are bounded tails, not
unbounded buffers. Git subprocesses are bounded too.

**Implication here.** `subprocess.run(timeout=...)` without a process group kills the direct child and
leaves its descendants running (RCO-09), so a timed-out gate keeps consuming the machine it was
limited to. The fix is process-group termination plus explicit reaping, with the timeout state kept
distinct from exit 124.

## 8. Truth comes from outside the system under test

**Driven by** RCO-01, RCO-14, RCO-20, RCO-21, RCO-22, RCO-23.

This is the principle the pack itself was built on, and the one this repository had already violated:
`tests/test_properties.py` judged `exhaustive_search` against itself, so a defect shared by both
sides was invisible. RCO-01 is that defect.

The benchmark issues extend it to the runtime: the oracle must never be the search under test; the
hidden gold relations, witnesses and scorer must be unreachable from the optimiser process; scoring
is a separate isolated phase. Metrics that cannot be measured are `null` with a reason, never
invented. Unavailable artifacts produce an adapter seam and an explicit blocked status, never a
fabricated result.

**Implication here.** `tests/independent_oracle.py` and `tests/test_bound_soundness.py` now supply
truth from outside the search. Every future soundness claim — beam search, neighbourhood moves,
guided ordering — inherits the same requirement: an independent truth table or a brute-force
optimum, not the production optimiser's own verdict.

---

## How to use this

Before starting a feature, check which principles it touches and how. Before claiming a result,
check principle 8: is the truth being compared against something that can share the defect?

The two defects found first (RCO-01, RCO-14) were both principle-8 and principle-4 violations
respectively — a self-referential oracle, and an arithmetic over-subtraction that turned a weak
bound into a false claim. Both were fixed before any new feature work, which is the ordering the
pack's dependency graph already implies.
