# Snapshot and Git integration

## Snapshot manifest

Resolve GitHub repository and base branch to an immutable SHA. Paginate eligible open PRs; fetch fork heads (e.g. PR refs) and verify their identity. Record PR ID, base/head SHA, metadata, changed files, draft status and fetch outcome. Exclude drafts by default with an override. Detect duplicate refs and record original population, eligible population and exclusion reasons separately. Unavailable PRs must not silently disappear. Support local repositories with explicit refs. Persist enough Git objects and manifest data for offline reuse; never re-resolve mutable names during replay.

## Merge engine

Investigate `git merge-tree --write-tree`, `git commit-tree`, `git worktree` and standard merge operations as needed. Use normal Git semantics, preserve changes and ancestry where applicable; record merge strategy/options, Git version/config and fixed commit metadata where required for reproducibility. Each ordered candidate starts from pinned B in an isolated worktree or equivalent isolated object/state context. Record each intermediate state, conflict evidence, exact sequence, result commit/tree SHA. Detect order-dependent outcomes. Never silently discard conflicting changes or invoke automatic repair. Do not change upstream or the user's working tree. Export the verified result as a local ref and optionally a Git bundle.

Cache merge results separately from verification where useful. State reuse must preserve semantics, including ancestry and ordered prefix where relevant; tree equality alone is not always sufficient for subsequent Git merges or builds.

For ordered integration, reuse the longest compatible recorded contiguous prefix: check out its recorded commit in the disposable worktree and merge only the remaining suffix. Any missing or unreadable prefix object, incompatible key or dirty worktree falls back to cold integration from the pinned base. Independent fresh verification bypasses all merge-state shortcuts and always integrates from the base. Per-run accounting records executed merge counts and prefix reuse counts so redundant merges remain measurable.

## Test requirements

Real Git fixture repositories, deterministic commits, conflict handling and cleanup; fork PR ingestion and pagination; immutable replay; duplicate refs; alternate orders; commit/tree identity; no upstream writes. Verify ancestry and content preservation, not merely exit codes.
