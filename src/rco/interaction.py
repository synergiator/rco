"""Deterministic PR interaction graph and order/neighborhood hints (RCO-19).

This module is a heuristic. Edges describe *observed overlap* between pull requests -- shared
paths, shared build/dependency files, overlapping diff hunks, duplicate patch identity and
stacked ancestry -- so that baseline orderings, proposal generation and diagnostics can use
interaction evidence instead of file counts. An edge is never a certified incompatibility: the
proof machinery reads only declared relations and verified outcomes, and this graph never prunes
a feasible superset or changes the cardinality objective.

Metadata is explicit about what is unknown. A PR with no ``changed_files`` records that fact in
``unknown`` rather than being treated as disjoint. Binary files have no parseable hunks, so hunk
overlap is unknown for them. Rename detection is left to Git: a rename shows up as the paths Git
reports, and the graph does not resolve rename chains or semantic equivalence. Duplicate patch
hints compare ``git patch-id --stable`` identity and stay heuristic; supersession is not inferred
as a separate relation kind -- a stacked descendant is only an ancestry hint and a duplicate is
only a duplicate-patch hint.

Sparse by construction: files are inverted into a path -> PR list index, and only PR pairs that
share an index entry are visited. File fanout and total edge count are capped (``MAX_FILE_FANOUT``
/ ``MAX_EDGES``) so a hot shared file in a large queue cannot create a quadratic edge set;
truncation is recorded on the graph and in its summary.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rco.models import PullRequest, Snapshot

#: Paths that commonly carry build/dependency metadata shared by unrelated PRs.
BUILD_FILE_NAMES = frozenset(
    {
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "poetry.lock",
        "uv.lock",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.toml",
        "Cargo.lock",
        "go.mod",
        "go.sum",
        "Gemfile",
        "Gemfile.lock",
        "Makefile",
        "CMakeLists.txt",
        "build.gradle",
        "pom.xml",
        "Dockerfile",
    }
)

#: File suffixes whose content has no textual hunks worth comparing.
BINARY_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".woff",
        ".woff2",
        ".class",
        ".jar",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".bin",
    }
)

#: Caps that keep the edge set bounded on large sparse or hot-file queues.
MAX_FILE_FANOUT = 32
MAX_EDGES = 20_000
#: Above this many PRs the graph stays path-only: per-PR Git hint extraction would spawn a
#: subprocess batch per PR, which is not worth it for a heuristic ranking.
MAX_GIT_HINT_PRS = 100

#: Edge weight per kind; the strongest kind observed for a pair names its edge.
_KIND_WEIGHT = {
    "shared_file": 1.0,
    "shared_build_file": 2.0,
    "shared_hunk": 2.5,
    "stacked": 3.0,
    "duplicate_patch": 4.0,
}
_KIND_ORDER = tuple(_KIND_WEIGHT)
_MULTIPLE_SEP = re.compile(r"/{2,}")


def normalize_path(path: str) -> str:
    """Canonical form for a Git-reported path: forward slashes, no ``./`` or redundant slashes."""
    normalised = path.replace("\\", "/")
    normalised = _MULTIPLE_SEP.sub("/", normalised)
    parts = [part for part in normalised.split("/") if part not in ("", ".")]
    return "/".join(parts)


def is_build_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name in BUILD_FILE_NAMES or name.endswith((".lock", ".gradle"))


def is_binary_path(path: str) -> bool:
    return path.lower().endswith(tuple(BINARY_SUFFIXES))


@dataclass(frozen=True, slots=True)
class InteractionEdge:
    """One observed interaction between two PRs. Heuristic evidence only."""

    left: str
    right: str
    kind: str
    weight: float
    source: str
    confidence: str = "heuristic"
    provenance: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "left": self.left,
            "right": self.right,
            "kind": self.kind,
            "weight": self.weight,
            "source": self.source,
            "confidence": self.confidence,
            "provenance": dict(self.provenance),
        }


def _canonical_pair(left: str, right: str, rank: Mapping[str, int]) -> tuple[str, str]:
    if rank.get(left, len(rank)) <= rank.get(right, len(rank)):
        return left, right
    return right, left


def _kind_rank(kind: str) -> int:
    try:
        return _KIND_ORDER.index(kind)
    except ValueError:  # pragma: no cover - defensive for future kinds
        return len(_KIND_ORDER)


@dataclass(slots=True)
class InteractionGraph:
    """Sparse undirected interaction graph over a snapshot's canonical PR ids."""

    ids: tuple[str, ...]
    edges: tuple[InteractionEdge, ...] = ()
    unknown: dict[str, tuple[str, ...]] = field(default_factory=dict)
    truncated: bool = False
    caps: dict[str, int] = field(default_factory=dict)
    _adjacency: dict[str, list[InteractionEdge]] = field(
        default_factory=lambda: defaultdict(list), init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        for edge in self.edges:
            self._adjacency[edge.left].append(edge)
            self._adjacency[edge.right].append(edge)

    # -- queries ----------------------------------------------------------------------

    def edges_of(self, pr_id: str) -> tuple[InteractionEdge, ...]:
        return tuple(self._adjacency.get(pr_id, ()))

    def neighbors(self, pr_id: str) -> tuple[str, ...]:
        rank = {item: index for index, item in enumerate(self.ids)}
        seen: set[str] = set()
        for edge in self._adjacency.get(pr_id, ()):
            seen.add(edge.right if edge.left == pr_id else edge.left)
        return tuple(sorted(seen, key=lambda item: (rank.get(item, len(rank)), item)))

    def neighborhood(self, pr_id: str) -> tuple[str, ...]:
        return self.neighbors(pr_id)

    def degree(self, pr_id: str) -> int:
        return len(self.neighbors(pr_id))

    def weighted_degree(self, pr_id: str) -> float:
        """Strongest incident edge weight per neighbor -- comparable across edge kinds."""
        strongest: dict[str, float] = {}
        for edge in self._adjacency.get(pr_id, ()):
            other = edge.right if edge.left == pr_id else edge.left
            strongest[other] = max(strongest.get(other, 0.0), edge.weight)
        return round(sum(strongest.values()), 6)

    def edge_count(self) -> int:
        return len(self.edges)

    # -- ranking / hints --------------------------------------------------------------

    def low_overlap_order(self, ids: Sequence[str]) -> tuple[str, ...]:
        """Rank PRs by actual overlap: fewest neighbors, then lowest weight, then canonical."""
        wanted = set(ids)
        pool = tuple(item for item in self.ids if item in wanted)
        pool = (*pool, *(item for item in ids if item not in set(self.ids)))
        rank = {item: index for index, item in enumerate(self.ids)}
        degrees: dict[str, int] = {}
        weights: dict[str, float] = {}
        for pr_id in pool:
            strongest: dict[str, float] = {}
            for edge in self._adjacency.get(pr_id, ()):
                other = edge.right if edge.left == pr_id else edge.left
                strongest[other] = max(strongest.get(other, 0.0), edge.weight)
            degrees[pr_id] = len(strongest)
            weights[pr_id] = round(sum(strongest.values()), 6)
        return tuple(
            sorted(
                pool,
                key=lambda pr: (
                    degrees.get(pr, 0),
                    weights.get(pr, 0.0),
                    rank.get(pr, len(rank)),
                    pr,
                ),
            )
        )

    def stacked_order(self, ids: Sequence[str]) -> tuple[str, ...]:
        """Order ids so observed ancestors precede descendants; stable on the rest."""
        selected = list(dict.fromkeys(ids))
        selected_set = set(selected)
        ancestors: dict[str, set[str]] = defaultdict(set)
        for edge in self.edges:
            if edge.kind != "stacked":
                continue
            if edge.left not in selected_set or edge.right not in selected_set:
                continue
            provenance = dict(edge.provenance)
            ancestor = provenance.get("ancestor", edge.left)
            descendant = provenance.get("descendant", edge.right)
            ancestors[descendant].add(ancestor)

        remaining = {pr: set(ancestors.get(pr, ())) & selected_set for pr in selected}
        rank = {item: index for index, item in enumerate(self.ids)}
        ordered: list[str] = []
        while remaining:
            ready = sorted(
                (pr for pr, deps in remaining.items() if not deps),
                key=lambda pr: (rank.get(pr, len(rank)), pr),
            )
            if not ready:  # cycle: fall back to canonical order for the rest deterministically
                ready = sorted(remaining, key=lambda pr: (rank.get(pr, len(rank)), pr))
            for pr in ready:
                ordered.append(pr)
                remaining.pop(pr, None)
            for deps in remaining.values():
                deps.difference_update(ready)
        return tuple(ordered)

    def hints(self) -> dict[str, Any]:
        """Proposal/diagnostic hints derived from the graph. Never a proof."""
        stacked = []
        duplicates = []
        for edge in self.edges:
            provenance = dict(edge.provenance)
            if edge.kind == "stacked":
                stacked.append(
                    {
                        "ancestor": provenance.get("ancestor"),
                        "descendant": provenance.get("descendant"),
                    }
                )
            elif edge.kind == "duplicate_patch":
                duplicates.append(
                    {"left": edge.left, "right": edge.right, "patch_id": provenance.get("patch_id")}
                )
        return {
            "heuristic": True,
            "stacked": stacked,
            "duplicate_patches": duplicates,
            "low_overlap_order": list(self.low_overlap_order(self.ids)),
        }

    def summary(self) -> dict[str, Any]:
        by_kind: dict[str, int] = {}
        for edge in self.edges:
            by_kind[edge.kind] = by_kind.get(edge.kind, 0) + 1
        return {
            "heuristic": True,
            "prs": len(self.ids),
            "edge_count": len(self.edges),
            "by_kind": dict(sorted(by_kind.items())),
            "degrees": {pr: self.degree(pr) for pr in self.ids},
            "unknown": {pr: list(items) for pr, items in sorted(self.unknown.items())},
            "truncated": self.truncated,
            "caps": dict(self.caps),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "ids": list(self.ids),
            "edges": [edge.to_dict() for edge in self.edges],
            "unknown": {pr: list(items) for pr, items in sorted(self.unknown.items())},
            "truncated": self.truncated,
            "caps": dict(self.caps),
        }


def _index(ids: Sequence[str], pr_id: str) -> int:
    for index, item in enumerate(ids):
        if item == pr_id:
            return index
    return len(ids)


def hunk_overlaps(
    hunks: Mapping[str, Mapping[str, Sequence[tuple[int, int]]]],
    *,
    slack: int = 0,
) -> list[tuple[tuple[str, str], str]]:
    """Pairs of PRs with overlapping changed-line intervals on a shared path.

    ``hunks`` maps ``pr_id -> path -> ((start, end), ...)``. Two PRs overlap on a path when an
    interval of one is within ``slack`` lines of an interval of the other. Sorted by
    ``(left, right, path)``.
    """
    result: list[tuple[tuple[str, str], str]] = []
    paths = sorted({path for per_pr in hunks.values() for path in per_pr})
    for path in paths:
        touching = sorted(
            (pr, per_pr[path]) for pr, per_pr in hunks.items() if per_pr.get(path)
        )
        for i in range(len(touching)):
            left, left_intervals = touching[i]
            for j in range(i + 1, len(touching)):
                right, right_intervals = touching[j]
                if _intervals_overlap(left_intervals, right_intervals, slack):
                    result.append(((left, right), path))
    return sorted(result, key=lambda item: (item[0][0], item[0][1], item[1]))


def _intervals_overlap(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
    slack: int,
) -> bool:
    for a_start, a_end in left:
        for b_start, b_end in right:
            if a_start - slack <= b_end and b_start - slack <= a_end:
                return True
    return False


def _git_hints(
    snapshot: Snapshot, ids: Sequence[str]
) -> tuple[
    dict[str, dict[str, tuple[tuple[int, int], ...]]],
    dict[str, str],
    list[tuple[str, str]],
    list[str],
] | None:
    """Real Git hints for a materialised snapshot, or ``None`` when unavailable or too large."""
    from rco import git_ops

    if len(ids) > MAX_GIT_HINT_PRS:
        return None
    repo = Path(snapshot.repo_path)
    if not repo.is_dir() or not (repo / ".git").exists():
        return None
    by_id = snapshot.by_id
    hunks: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {}
    patch_ids: dict[str, str] = {}
    binary_prs: list[str] = []
    for pr_id in ids:
        head = by_id[pr_id].sha
        if not head:
            continue
        hunks[pr_id] = git_ops.diff_hunks(repo, snapshot.base_sha, head)
        if git_ops.binary_changed_files(repo, snapshot.base_sha, head):
            binary_prs.append(pr_id)
        patch = git_ops.patch_id(repo, snapshot.base_sha, head)
        if patch:
            patch_ids[pr_id] = patch
    stacked: list[tuple[str, str]] = []
    heads = {pr_id: by_id[pr_id].sha for pr_id in ids if by_id[pr_id].sha}
    for descendant, head in heads.items():
        ancestors = git_ops.ancestor_heads(repo, snapshot.base_sha, head)
        for ancestor, ancestor_sha in heads.items():
            # Same head commit means a duplicate patch, not a stack.
            if ancestor != descendant and ancestor_sha != head and ancestor_sha in ancestors:
                stacked.append((ancestor, descendant))
    stacked.sort()
    return hunks, patch_ids, stacked, binary_prs


def build_interaction_graph(
    snapshot: Snapshot,
    *,
    include_git_hints: bool = True,
    file_fanout: int | None = None,
    max_edges: int | None = None,
    diff_hunks: Mapping[str, Mapping[str, Sequence[tuple[int, int]]]] | None = None,
    patch_ids: Mapping[str, str] | None = None,
    stacked: Iterable[tuple[str, str]] | None = None,
    binary_prs: Iterable[str] | None = None,
) -> InteractionGraph:
    """Build the deterministic interaction graph from snapshot metadata and Git hints.

    With ``include_git_hints`` the graph additionally reads diff hunks, patch ids and ancestry
    from the snapshot's materialised repository when one exists; synthetic snapshots (no repo)
    keep the path-level graph and record the unavailable facts in ``unknown``. Callers may pass
    precomputed maps instead.
    """
    rank = {pr_id: index for index, pr_id in enumerate(snapshot.canonical_ids)}
    ids = snapshot.canonical_ids
    by_id = snapshot.by_id
    caps = {
        "file_fanout": MAX_FILE_FANOUT if file_fanout is None else file_fanout,
        "edges": MAX_EDGES if max_edges is None else max_edges,
    }
    unknown: dict[str, tuple[str, ...]] = {}

    hunks: Mapping[str, Mapping[str, Sequence[tuple[int, int]]]] | None = diff_hunks
    patch_map: Mapping[str, str] | None = patch_ids
    stacked_pairs: Iterable[tuple[str, str]] | None = stacked
    binary_set: set[str] = set(binary_prs or ())
    git_available = True
    if include_git_hints and (
        hunks is None
        or patch_map is None
        or stacked_pairs is None
        or binary_prs is None
    ):
        hinted = _git_hints(snapshot, ids)
        if hinted is None:
            git_available = False
        else:
            git_hunks, git_patches, git_stacked, git_binary = hinted
            hunks = git_hunks if hunks is None else hunks
            patch_map = git_patches if patch_map is None else patch_map
            stacked_pairs = git_stacked if stacked_pairs is None else stacked_pairs
            if binary_prs is None:
                binary_set = set(git_binary)

    if include_git_hints and not git_available:
        for pr_id in ids:
            facts = list(unknown.get(pr_id, ()))
            for fact in ("patch_id", "ancestry"):
                if fact not in facts:
                    facts.append(fact)
            unknown[pr_id] = tuple(facts)

    # Inverted index: normalised path -> canonical PR ids touching it.
    index: dict[str, list[str]] = defaultdict(list)
    for pr_id in ids:
        pr: PullRequest = by_id[pr_id]
        paths = tuple(dict.fromkeys(normalize_path(p) for p in pr.changed_files if p))
        if not paths:
            facts = list(unknown.get(pr_id, ()))
            facts.append("changed_files")
            if "hunks" not in facts:
                facts.append("hunks")
            unknown[pr_id] = tuple(facts)
            continue
        for path in sorted(paths):
            index[path].append(pr_id)
        if (
            any(is_binary_path(path) for path in paths)
            or pr_id in binary_set
            or (not git_available and include_git_hints)
        ):
            unknown[pr_id] = (*unknown.get(pr_id, ()), "hunks")

    pairs: dict[tuple[str, str], dict[str, Any]] = defaultdict(
        lambda: {"files": [], "build_files": [], "hunks": [], "kinds": set()}
    )
    truncated = False

    for path in sorted(index):
        touching = index[path]
        if len(touching) < 2:
            continue
        if len(touching) > caps["file_fanout"]:
            truncated = True
            touching = touching[: caps["file_fanout"]]
        build = is_build_file(path)
        for left_index in range(len(touching)):
            for right_index in range(left_index + 1, len(touching)):
                left, right = _canonical_pair(touching[left_index], touching[right_index], rank)
                bucket = pairs[(left, right)]
                bucket["files"].append(path)
                if build:
                    bucket["build_files"].append(path)
                bucket["kinds"].add("shared_build_file" if build else "shared_file")

    if hunks:
        per_pair_hunks: dict[tuple[str, str], list[str]] = defaultdict(list)
        for (left, right), path in hunk_overlaps(hunks):
            if left in by_id and right in by_id:
                per_pair_hunks[_canonical_pair(left, right, rank)].append(path)
        for pair, paths in per_pair_hunks.items():
            bucket = pairs[pair]
            bucket["hunks"].extend(sorted(set(paths)))
            bucket["kinds"].add("shared_hunk")

    if patch_map:
        for left in ids:
            left_id = patch_map.get(left)
            if not left_id:
                continue
            for right in ids[rank[left] + 1 :]:
                if patch_map.get(right) == left_id:
                    bucket = pairs[_canonical_pair(left, right, rank)]
                    bucket["kinds"].add("duplicate_patch")
                    bucket["patch_id"] = left_id

    for ancestor, descendant in stacked_pairs or ():
        if ancestor in by_id and descendant in by_id and ancestor != descendant:
            left, right = _canonical_pair(ancestor, descendant, rank)
            bucket = pairs[(left, right)]
            bucket["kinds"].add("stacked")
            bucket["stacked"] = (ancestor, descendant)

    edges: list[InteractionEdge] = []
    for left, right in sorted(pairs, key=lambda pair: (rank[pair[0]], rank[pair[1]])):
        if len(edges) >= caps["edges"]:
            truncated = True
            break
        bucket = pairs[(left, right)]
        kind = max(
            bucket["kinds"],
            key=lambda item: (_KIND_WEIGHT.get(item, 0.0), -_kind_rank(item)),
        )
        weight = _KIND_WEIGHT.get(kind, 1.0)
        provenance: dict[str, str] = {}
        if bucket["hunks"]:
            provenance["hunks"] = ",".join(bucket["hunks"][:16])
        if bucket["files"]:
            provenance["files"] = ",".join(bucket["files"][:16])
        if bucket.get("patch_id"):
            provenance["patch_id"] = str(bucket["patch_id"])
        if bucket.get("stacked"):
            ancestor, descendant = bucket["stacked"]
            provenance["ancestor"] = ancestor
            provenance["descendant"] = descendant
        source = {
            "shared_file": "changed_files",
            "shared_build_file": "changed_files",
            "shared_hunk": "diff_hunks",
            "stacked": "ancestry",
            "duplicate_patch": "patch_id",
        }.get(kind, "changed_files")
        edges.append(
            InteractionEdge(
                left=left,
                right=right,
                kind=kind,
                weight=weight,
                source=source,
                confidence="heuristic",
                provenance=tuple(sorted(provenance.items())),
            )
        )

    return InteractionGraph(
        ids=ids,
        edges=tuple(edges),
        unknown=unknown,
        truncated=truncated,
        caps=caps,
    )


__all__ = [
    "BINARY_SUFFIXES",
    "BUILD_FILE_NAMES",
    "InteractionEdge",
    "InteractionGraph",
    "MAX_EDGES",
    "MAX_FILE_FANOUT",
    "build_interaction_graph",
    "hunk_overlaps",
    "is_binary_path",
    "is_build_file",
    "normalize_path",
]
