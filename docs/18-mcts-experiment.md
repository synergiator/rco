# Ordered-prefix Monte Carlo tree search

**Review recommendation.** Keep this experiment separate from the performance stack.
At 24 evaluations, the tree had no consistent advantage over the same proposals and
scoring rule with a flat selection. Finding a first passing candidate was the most
important issue on dense queues. The halving safeguard reduced that risk, but it
sometimes traded away many PRs.

## How to run it

Use the [README configuration](../README.md#optional-monte-carlo-tree-search) with
the repository's existing gates. Both the flat control and the tree use the normal
budgeted optimizer. The exact reference remains independent.

| Field under `optimization.mcts` | Default | Effect |
| --- | ---: | --- |
| `rounds` | 0 | Maximum real proposals for this stage. Zero leaves it off |
| `width` | 32 | Upper limit on distinct ordered completions per round |
| `simulations` | 64 | Rollouts per nontrivial pool. Zero picks the highest score directly |
| `exploration` | 0.25 | Exploration coefficient in the tree |
| `widening` | 1.5 | Multiplier on the square root of one plus node visits |
| `halving_after` | 0 | Consecutive conclusive misses before shrinking seed sets when there is no witness. Zero disables it |

The whole-set probe goes first. When enabled, MCTS uses the early delta-debugging slot,
followed by any requested adaptive large-neighborhood search (ALNS) rounds. All stages
share the same logical evaluation ledger. A typical 24-evaluation run spends three on
whole-set orders, leaving 21 for this stage. A verified full set can finish earlier.

### What the tree learns

1. Build a fresh pool using failed-order repairs, replacements around the best passing
   order, shared-file information and random restarts. Apply group and dependency
   closure, hard constraints and the configured order generator. Consider at most
   eight generated orders per sampled subset, respecting smaller configured caps.
2. Score each completion by size, potential gain, a Bayesian probability estimate,
   ordered-prefix history and predicted work. The adaptive ranker supplies the
   optional Rust or Python posterior, its uncertainty bonus and shared-hunk cost.
   Incremental checking adds a square-root length penalty. The `no_bayes` control
   removes the posterior but keeps the work penalty and prefix history.
3. Build a tree over the legal pool. Compress common runs and give a complete order
   its own stop branch. At a node with N visits, allow up to
   `ceil(widening * sqrt(N + 1))` children, expanding in decreasing predicted
   utility. Use UCT for visited branches. Sample a suffix with weight
   `0.02 + utility` and propagate its predicted utility to ancestors. Descend by
   visit count, then accumulated utility. Submit just one complete order.
4. Discard simulated values after each proposal. Retain the observed outcomes in a
   prefix trie. Positive merge conflict evidence or a failed intermediate gate can
   suggest a repair. An unsuccessful prefix gets a soft penalty and remains eligible.
   Inconclusive outcomes supply no label. Checkpoint replay restores the recorded
   failure step and uses independent seeded random streams for proposals and rollouts.

A round operates on a bounded list of already scored completions. It cannot discover
an order outside that pool. The flat control tests how much the extra sampling and
branch selection help. For identical input history, both variants start from the same
pool. Once they choose different candidates their histories can diverge.

The optional safeguard applies to both variants. After six distinct conclusive misses
in these runs, start with a random half of the eligible IDs. Halve the target after
each further conclusive miss, down to one ID. Dependencies may enlarge the target.
Return to the normal proposal rules once a witness is found. If a legal pool cannot
be filled at all, the remaining optimizer stages retain the unused budget.

### Evidence and reporting

`search.mcts` reports trials, simulated rollouts, expansions, depth in branching
decisions, proposals, improvements, halving trials and prefix statistics. A prefix
hit is a lookup in the advisory history. The separate `accounting.prefix_steps_reused`
counter measures actual Git prefix reuse. The existing evaluator, certified bound
logic and fresh final verification remain in charge of all claims. A simulated
reward cannot certify a candidate, cut an order or reduce an upper bound.

## Measurement protocol

All runs used Python 3.12.16, Git 2.56.1, one worker per optimizer, the Python posterior,
permutation ordering and at most three generated orders per subset. Each budgeted
case allowed 24 logical candidate requests, including cache hits. Equal budgets can
cost very different amounts of work. The Git track used independent temporary
repositories, cold output directories and real shell gates. Several runs shared the
host. Treat elapsed times as diagnostics only. A zero means the search returned no
passing nonempty order within budget. It does not show that the queue is infeasible.

The six-PR Git demo checks the page budget and import interaction. The larger Git
fixtures and the fast synthetic track use seeded queues with two pairs of conflicting
file additions, a semantic conflict, a producer and consumer, and a repair triple per
block. A repair can make a failing subset pass. In dense queues there are one, three
and six blocks for 20, 50 and 100 PRs. Sparse queues have one block. The synthetic
track checks equivalent rules in memory, without Git-derived hunk information or a
fresh release export. The two tracks can follow different search paths. No fixture
labels enter the search. These generated queues do not establish performance on production PR histories.

### Git fixture results

The six-PR exhaustive reference certified four passing PRs under both policies
using 66 logical evaluations per policy. MCTS found four in 24 under each policy,
with an upper bound of six. ALNS found four under final and three under incremental
verification. Flat selection found three and four respectively.

Each larger Git fixture used seed 1. Cells show the freshly verified size. All
budgeted upper bounds remained at the queue size. These results measure the
quality of the candidates found, without proving the larger optima.

| PRs | Policy | Baseline | ALNS | Flat | MCTS | Flat with halving | MCTS with halving |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 20 | Final | 9 | 17 | 13 | 17 | 13 | 17 |
| 20 | Incremental | 9 | 15 | 16 | 17 | 16 | 16 |
| 50 | Final | 12 | 21 | 0 | 40 | 6 | 6 |
| 50 | Incremental | 12 | 27 | 35 | 36 | 34 | 35 |
| 100 | Final | 11 | 18 | 0 | 0 | 6 | 6 |
| 100 | Incremental | 11 | 19 | 70 | 72 | 72 | 6 |

On the 100-PR incremental case, MCTS required 617 gate executions to return 72 PRs.
Flat selection returned 70 in 620 executions and ALNS returned 19 in 139. A large
share of the improvement over ALNS on this fixture also appeared without the tree.
On the same fixture the safeguard reduced MCTS from 72 to six. It secured a small
candidate at the cost of changing subsequent proposals.

To check the effect of spending more on ALNS, two follow-ups used the same
100-PR incremental snapshot. With 48 requests it selected 43 PRs in 380 gate
executions. With 64 requests it selected 60 in 711. These additional runs bracket
the 617 gate executions of MCTS. They are separate from the 24-request cases and
do not establish a wall-clock speedup. Worktree and merge costs also differ.

### Synthetic results

The first comparison used seeds 1–12, both policies, three dense sizes and two sparse
sizes. Each cell is mean selected PRs including zeros, followed by the number of cases
with no candidate. Compare within each row because the queue mix differs.

| Cohort | Cases | Existing baseline | ALNS | Flat | MCTS | MCTS without posterior |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Dense | 72 | 7.54 / 5 | 15.07 / 0 | 17.11 / 26 | 16.07 / 27 | 11.36 / 34 |
| Sparse | 48 | 4.85 / 18 | 47.65 / 0 | 56.96 / 6 | 62.35 / 1 | 64.19 / 2 |

Across all 120 cases MCTS beat the flat control 42 times, tied 44 and lost 34.
On dense 100-PR queues under final verification it found no candidate in 11 of 12
cases. Under incremental checking across both densities, MCTS averaged 41.37 PRs
and flat selection averaged 43.42. ALNS averaged 25.58 and always found a witness.

Two follow-up cohorts each used 72 new dense cases. They test different changes,
so comparisons are paired **within** a cohort only.

| Seeds and experiment | ALNS | Flat | MCTS | Modified flat | Modified MCTS |
| --- | ---: | ---: | ---: | ---: | ---: |
| 101–112, switch to ALNS after 12 proposal rounds | 13.94 / 0 | 16.61 / 25 | 16.25 / 26 | 10.53 / 6 | 10.12 / 9 |
| 201–212, halve after six misses | 13.19 / 0 | 13.60 / 32 | 12.96 / 31 | 13.75 / 0 | 13.44 / 0 |

Halving eliminated empty outcomes in this sample for both strategies. With halving,
MCTS won 25 times against flat selection, tied 18 and lost 29. Against ALNS it split
34 wins and 34 losses with four ties. The six-miss threshold is an experimental
choice. These observations provide no guarantee for a new repository.

## Reproduction

From the repository root with Git, uv and a POSIX shell, run the following in Bash.
The first command installs the project and its development dependencies. The optional
Rust scorer is unnecessary for these measurements.

```bash
uv sync --frozen --group dev --python 3.12
uv run --no-sync pytest -q tests/test_mcts.py
mkdir -p benchmark-results/mcts
out=benchmark-results/mcts
run_compare_mcts() {
    uv run --no-sync python -m examples.compare_mcts --budget 24 "$@"
}
run_compare_mcts --track git --sizes 6 > "$out/demo.jsonl"
run_compare_mcts --track git --sizes 20 50 100 \
    --methods baseline alns flat mcts flat_halving mcts_halving > "$out/git.jsonl"
for budget in 48 64
do
    uv run --no-sync python -m examples.compare_mcts --track git --seeds 1 --sizes 100 \
        --methods alns --policies incremental --budget "$budget"
done > "$out/cost-check.jsonl"
run_compare_mcts --track synthetic --seeds {1..12} --sizes 20 50 100 \
    --methods baseline alns flat mcts no_bayes > "$out/dense.jsonl"
run_compare_mcts --track synthetic --seeds {1..12} --density sparse --sizes 50 100 \
    --methods baseline alns flat mcts no_bayes > "$out/sparse.jsonl"
run_compare_mcts --track synthetic --seeds {101..112} --sizes 20 50 100 \
    --methods alns flat mcts flat_alns mcts_alns > "$out/heldout.jsonl"
run_compare_mcts --track synthetic --seeds {201..212} --sizes 20 50 100 \
    --methods alns flat mcts flat_halving mcts_halving > "$out/halving.jsonl"
for dataset in demo git dense sparse heldout halving
do
    uv run --no-sync python -m examples.summarize_mcts "$out/$dataset.jsonl" > "$out/$dataset.md"
done
```

The example checks logical budgets and replays each nonempty synthetic witness.
The six-PR Git comparison runs the independent exhaustive reference first and checks
the interval reported by every heuristic. The summarizer checks pairing, snapshot
identity, accounting, Git evidence and bounds. CI runs a small Git comparison and
a single-seed synthetic smoke test. It has no performance or win-rate threshold.

## Algorithm background

- Kocsis and Szepesvári, [Bandit Based Monte-Carlo Planning](https://doi.org/10.1007/11871842_29), 2006. Basis of the UCT selection rule.
- Chaslot and colleagues, [Progressive Strategies for Monte-Carlo Tree Search](https://cris.maastrichtuniversity.nl/en/publications/progressive-strategies-for-monte-carlo-tree-search/), 2008. Background on controlling branching in large trees.
- Couëtoux and colleagues, [Continuous Upper Confidence Trees](https://doi.org/10.1007/978-3-642-25566-3_32), 2011. Related work on progressive widening.

The finite pool, scoring formula, soft prefix penalties and halving policy are local
design choices. The measurements above come from RCO runs.
