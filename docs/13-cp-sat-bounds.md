# CP-SAT certified bounds and constraint provenance

Milestone 2, bound half. This page documents the constraint model that replaces the greedy
matching bound, the provenance rule that decides which constraints may restrict it, and the
measured effect on the demo repositories. It also records the decision this implementation
embeds, as a **Proposed ADR** (see the end of this page) rather than an edit to
[`11-decisions.md`](11-decisions.md).

## The problem the bound solves

`independent_set_upper_bound` certifies `n − ν` where `ν` is a greedy maximal matching over the
*declared* incompatibility graph. With no declared relations its value is `K`, the whole eligible
set. On the six-PR demo that means certifying 6 while 4 PRs verify: a certified gap of 2 that no
amount of search can close, because nothing in the declared problem excludes the missing two.

A CP-SAT model over the same declared relations is a **relaxation** of the real selection
problem. Every genuinely feasible selection satisfies it, so the model's maximum is an upper
bound on the true optimum — and, unlike the matching bound, it can combine incompatibilities,
dependencies and all-or-nothing groups exactly instead of subtractively.

## Model

One Boolean `x_i` per candidate PR in the pool; objective `maximize Σ x_i`.

| Constraint | Encoding | Source |
| --- | --- | --- |
| Incompatibility `(a, b)` | `x_a + x_b ≤ 1` | declared relation |
| Dependency `a depends_on b` | `x_a ≤ x_b` | declared relation |
| All-or-nothing group `G` | `Σ_{i∈G} x_i == |G| · g`, `g` Bool | declared relation |
| Must-include `i` | `x_i == 1` | declared relation |
| Must-exclude `i` | `x_i == 0` | declared relation |
| No-good for subset `S` | `Σ_{i∈S}(1−x_i) + Σ_{i∉S}x_i ≥ 1` | conclusive evidence, canonical ordering only |
| Group member not in the pool | `x_i == 0` for every member | declared group that cannot be completed |
| Dependency support not in the pool | `x_dependent == 0` | declared dependency that cannot be satisfied |

Two cases are handled as model-level facts rather than error paths:

- **A must-include PR outside the pool** makes the model infeasible; the bound is 0 and the
  reason is reported. The caller (`adaptive_search`) already returns `INFEASIBLE` for the same
  condition, so the two agree.
- **A group with an unselectable member** is unsatisfiable as declared, so no member can be
  selected. Encoding that as `x_i == 0` for each member keeps the model a relaxation of the
  declared problem: it excludes only sets the declared group policy already excludes.

The result is a `BoundResult` carrying the bound, the CP-SAT-implied maximal selection, the
solver status, and every constraint with its provenance. `src/rco/solver.py` imports nothing from
`rco.runner`, `rco.optimization` or `rco.git_ops`; it takes identities and a relation-shaped
object, so it is testable on its own.

The implied maximal selection is what the specification asks the solver to contribute to the
adaptive search ("generate large promising candidates from CP-SAT"). It is a **proposal**: a
model maximum is not a buildable set, and it is evaluated like any other candidate.

## The proposal path

`adaptive_search` runs the proposal as step 3, after the whole-set probe and the greedy
baselines and before the seeded random subsets. The model is re-solved with the evidence
gathered so far, because proven no-goods from the first steps make the proposal a genuinely
different — and usually larger — set than the whole-set probe. A proposal is evaluated only when
all of these hold:

- it comes from a solved model with `source == solver`;
- every proposed identity is in the pool and the set is admissible under the declared relations;
- it is strictly larger than the current incumbent and has not already been evaluated (the
  whole-set probe is not repeated under a new name);
- the budget can pay for **every** declared order of the set. A proposal that does not fit is
  skipped whole, with a note saying how many evaluations it needed. Truncating an order list
  would record a failure the search never observed.

A pass makes it the incumbent like any other verified candidate; a failure only adds a note. It
never changes status, never certifies anything, and never bypasses the fresh re-verification in
`run_optimize`. On the demo the proposal is evaluated twice, in the two canonical runs, and fails
verification both times: the relaxation maximum keeps a cross-PR invariant it cannot see. Both
permutation runs skip it because their model has no certified constraints, so the maximum is the
whole eligible set, which was already evaluated. Evaluation counts and selected counts are
identical to the bound-only increment.

## Provenance

Every constraint is classified, and only two of the three classes may restrict the certified
model:

| Class | Meaning | In the certified model? |
| --- | --- | --- |
| `explicit` | Declared policy: `optimization.relations` from configuration. | yes |
| `proven` | Derived from conclusive evidence whose scope covers the declared order space. | yes |
| `heuristic` | A hypothesis, a ranking, or evidence from a sampled order space. | **no** — recorded and reported, `applied: false` |

The rule is the specification's, from [`05-optimization.md`](05-optimization.md) §"Constraint
model": *"Preserve provenance, proof scope and classification for each constraint … Only the
first two may restrict exact search."*

### When a failure is proof

`classify_failures` decides, once, from the evaluated assignments the search recorded:

- **`ordering: canonical`** — a subset has exactly one candidate order, so a conclusive failure
  of that ordered candidate is a conclusive failure of the subset. The no-good excludes exactly
  that set, which is what the evidence supports and what ADR-004 specifies.
- **`ordering: permutation`** — `iter_permutations_of` *samples* orders lazily, bounded by
  `max_permutations_per_subset` (and never by the legacy `max_permutation_size` fallback, which
  is now only accepted for configuration compatibility). A set that failed every sampled order
  is not proven infeasible: an untried order may pass. "Set `S` fails" is not even expressible as
  evidence about the set. Every permutation-mode no-good is therefore `heuristic`, and the
  certified model for a permutation run contains no no-goods at all.
- **Inconclusive outcomes** — `Evaluation.conclusive_failure` is true only for `MERGE_CONFLICT`,
  `BUILD_FAILURE` and `TEST_FAILURE` (`CONCLUSIVE_FAILURES` in `models.py`). `TIMEOUT`,
  `INFRASTRUCTURE_FAILURE`, `FLAKY` and `UNRESOLVED` are dropped before any constraint is built.
- **A recorded order that is not the canonical order of its own identities** — evidence about a
  permutation, classified `heuristic` even under canonical ordering. This keeps the classifier
  honest if an evaluator ever reports a reordered candidate.
- **No canonical order supplied** — with no snapshot order there is no way to show that a
  recorded assignment *is* the declared order space of its subset, so nothing is proven. A
  guessed order could certify a no-good for an assignment the search never evaluated, so the
  evidence is recorded as `heuristic` and the bound comes from declared relations alone.

Dropping a proven no-good only relaxes the model further, so `solver.max_no_goods` (default
2000) caps model size without affecting soundness.

## The soundness argument

1. The certified model contains only constraints that no feasible selection can violate:
   `explicit` constraints are the declared problem, `proven` no-goods exclude a set already shown
   conclusively infeasible over the whole declared order space, and the two structural
   completions above exclude sets the declared policy already excludes. Feasible selections are
   therefore a subset of the model's feasible selections.
2. Maximising `Σ x_i` over a superset of the feasible selections cannot fall below the true
   optimum, so the model maximum is a valid upper bound.
3. Heuristic constraints are excluded, because a no-good from sampled orders *can* exclude the
   true optimum; that is exactly the failure mode that would make the bound unsound.

Two tests assert the resulting inequality directly against the independent reference for every
fixture in `tests/test_solver.py::FIXTURE_FAMILIES`, under both ordering policies: the cold solve
(`compute_bound(...).value >= exhaustive_search(...).lower_bound`) and the bound the search
actually reports after tightening its model with the evidence it gathered.

## Determinism

CP-SAT must not make two identical runs disagree:

- `num_search_workers = 1` — one search worker, so no parallel portfolio races.
- `random_seed = optimization.seed` — one seed for the whole run.
- `randomize_search = False` — fixed search branching.
- `max_deterministic_time = solver.max_deterministic_time` (default 30) — a **deterministic**
  limit, not wall-clock, so the limit itself does not depend on machine speed.
- The second stage fixes `Σ x_i == optimum` and minimises `Σ rank(i)·x_i`, so the reported
  *selection* does not depend on the solver's internal tie-breaking.

`test_two_runs_report_the_identical_bound_and_selection` and
`test_solver_bound_is_deterministic_across_search_runs` assert identical bound, selection and
constraint list across repeated solves.

A model that is not solved to optimality certifies nothing. `BoundStatus.UNKNOWN` and
`MODEL_ERROR` both fall back rather than reporting a possibly non-optimal model value as a bound.

## Fallback and configuration

`optimization.solver`:

```yaml
optimization:
  solver:
    enabled: true                  # default
    max_deterministic_time: 30.0   # deterministic units
    max_no_goods: 2000
```

The default is **enabled**, because the provenance rule — not an off switch — is what makes a
solver bound sound. Choosing the weaker bound by default would leave the measured 6-vs-4 gap in
place for no gain in soundness. The matching bound remains the fallback and keeps working with
`ortools` absent; `independent_set_upper_bound` is unchanged and its tests still pass.

Degradation is explicit, never silent. `BoundAssessment` records `source` (`solver` / `matching`
/ `exhaustive`), `degraded`, `solver_status` and a `detail` naming the reason. The bound falls
back to matching when:

| Condition | `degraded` | Reported detail |
| --- | --- | --- |
| `ortools` not importable | yes | the import error |
| Actionable at import, e.g. a broken wheel | yes | `CP-SAT is not importable (…)` |
| Model not solved to optimality | yes | solver status and the matching value used |
| Solver value below a verified incumbent | yes | cannot both be true; weaker bound reported |
| Solver value above the matching bound | yes | a relaxation over the same constraints cannot exceed it |
| `solver.enabled: false` | no | "solver disabled by configuration" |

`test_unavailable_solver_degrades_to_matching_and_reports_it` monkeypatches the loader rather than
uninstalling `ortools`.

## Report provenance

`build_report` gains one additive key, `search.bound`:

```json
{
  "source": "solver",
  "value": 4,
  "relaxed": true,
  "degraded": false,
  "solver_status": "OPTIMAL",
  "detail": "23 constraints in the certified model",
  "constraints": [{"kind": "nogood", "prs": ["1","2"], "provenance": "proven",
                   "detail": "…", "applied": true}],
  "constraints_by_provenance": {"explicit": [], "proven": [...], "heuristic": []},
  "certified_constraint_count": 23,
  "heuristic_constraint_count": 0,
  "declared_relations": {"must_include": [], "must_exclude": [], "incompatible": [],
                         "dependencies": [], "groups": []}
}
```

All pre-existing keys are untouched, and `render_markdown` adds a `## Certified bound` section
plus a one-line source next to the `upper bound` row. `relaxed` is always true: the number is an
upper bound over a relaxation and never a feasible selection.

## Measured results

Host: Linux, Python 3.12.12, `ortools` 9.15.6755. CP-SAT import time 0.011 s.

`uv run python examples/demo.py`, six-PR interactions fixture under all four policy/ordering
combinations, plus the three-PR repair fixture in exact mode. Selected counts are **unchanged**
(4 / 4 / 3 / 4 / 3); the bound moved:

| run | selected | certified bound before | after | status before | after |
| --- | --- | --- | --- | --- | --- |
| interactions, `final` + `canonical` | 4 of 6 | 6 | **4** | `FEASIBLE` | **`OPTIMAL`** |
| interactions, `final` + `permutation` | 4 of 6 | 6 | 6 | `FEASIBLE` | `FEASIBLE` |
| interactions, `incremental` + `canonical` | 3 of 6 | 6 | **5** | `FEASIBLE` | `FEASIBLE` |
| interactions, `incremental` + `permutation` | 4 of 6 | 6 | 6 | `FEASIBLE` | `FEASIBLE` |
| repair, `exact` | 3 of 3 | 3 | 3 | `OPTIMAL` | `OPTIMAL` |

Evaluation counts are unchanged (40 / 159 / 43 / 165 / 1): the bound costs no oracle calls.

Reading the table:

- `final` + `canonical` closes the gap completely. The canonical search evaluates one order per
  subset, so 23 conclusive failures become 23 `proven` no-goods and the model maximum is 4. The
  verified incumbent meets it and the run reports `OPTIMAL` instead of `FEASIBLE`.
- `incremental` + `canonical` improves 6 → 5 but not to 3. Under the incremental policy a
  candidate can fail because an *intermediate prefix* fails, which is a property of the order
  rather than the set; the canonical pairing still makes that a statement about the set, so the
  no-goods are sound, but the search evaluates fewer sets before the bound is recomputed, and the
  remaining gap needs evidence the budget did not buy.
- Both `permutation` runs stay at 6 with **0 certified** and 142 / 112 heuristic constraints. This
  is the provenance rule doing its job: sampled-order failures cannot certify anything, so the
  bound is exactly the matching bound. Reporting 6 is weaker than reporting 4 and is the only
  defensible number for that policy.

`uv run pytest -q`: **196 passed**. `uv run ruff check .`: clean.

## Proposed ADR

> **ADR-11x — A CP-SAT bound is certifying only through its provenance filter**
>
> **Decision.** Certify the upper bound by maximising `Σ x_i` over a CP-SAT model that contains
> only `explicit` (declared) and `proven` (conclusively established over the declared order space)
> constraints. Record `heuristic` constraints in the report and keep them out of the model. Enable
> the solver by default; fall back to the matching bound whenever the model is unavailable,
> unsolved, or inconsistent with the matching bound or a verified incumbent, and report which of
> those happened.
>
> **Reason.** A relaxation maximum is sound by construction, so the only way a solver bound can
> be wrong is by admitting an unjustified constraint. Under `ordering: canonical` a conclusive
> failure of a subset is a statement about that subset; under `ordering: permutation` the same
> observation is a sample and a no-good built from it can exclude the true optimum. Making the
> distinction a property of the constraint — not a property of the code path that built it —
> means the bound cannot be tightened by evidence that does not support it. Enabling by default
> costs nothing in soundness and removes the measured 6-vs-4 certified gap on the demo.
>
> **Cost.** `ortools` becomes a runtime dependency (29.8 MB wheel, ~0.01 s import) and a run pays
> a small deterministic solve per bound computation (twice in the adaptive search: before and
> after evidence collection). Permutation runs gain a reported constraint list they cannot use,
> so the report is larger. One more failure mode exists — an inconsistent solver value — and is
> handled by discarding the solver result and reporting the degradation.

## Limitations

- Only pairwise incompatibilities are declared today; the model already supports higher-order
  prohibitions (`Σ_{i∈H} x_i ≤ |H|−1`), but no configuration entry produces one, so the encoding
  is not exercised through `Relations`. Adding it needs a relation kind outside this lane's file
  allowlist.
- Duplicate and supersession policies are not modelled: `Relations` has no field for them, and
  the model cannot invent one.
- The permutation-mode bound is the matching bound. That is a property of sampled order spaces,
  not a missing feature: certifying a tighter number there requires proving something about
  untried orders.
- Under `incremental`, a prefix failure is a property of the order, so the bound converts to a
  set-level no-good only under canonical ordering — which is what the table shows.
