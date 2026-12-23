"""PR interaction graph and the corrected low-overlap heuristic (RCO-19).

The graph is a deterministic heuristic: shared paths, overlapping diff hunks, shared
build/dependency files, duplicate patches and stacked ancestry. It ranks baseline orders and
exposes proposal/diagnostic hints. It is never a certified incompatibility and never prunes a
feasible superset: the cardinality objective and proof machinery are unchanged.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from rco import git_ops, interaction
from rco.config import RunConfig
from rco.models import PullRequest, Snapshot
from rco.optimization import (
    Relations,
    _baseline_orders,
    adaptive_search,
    compute_bound,
    greedy_prefix_search,
)
from tests.independent_oracle import Oracle, snapshot_of


def make_snapshot(
    ids: list[str],
    *,
    files: dict[str, list[str]] | None = None,
    lines: dict[str, int] | None = None,
    repo_path: str = "/unused",
    base_sha: str = "a" * 40,
) -> Snapshot:
    return Snapshot(
        repo_path=repo_path,
        repo_identity="interaction-test",
        base_ref="main",
        base_sha=base_sha,
        git_version="git version test",
        total_open_prs=len(ids),
        prs=tuple(
            PullRequest(
                id=pr,
                ref=f"refs/heads/pr/{pr}",
                sha=f"{index:040x}",
                changed_files=tuple((files or {}).get(pr, ())),
                changed_lines=(lines or {}).get(pr, 1),
            )
            for index, pr in enumerate(ids, start=1)
        ),
    )


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env=env, check=False
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr}")
    return completed.stdout


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "RCO Test")
    _git(path, "config", "user.email", "rco-test@localhost.invalid")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "story.txt").write_text("\n".join(f"line {i}" for i in range(1, 31)) + "\n")
    (path / "old.txt").write_text("old content\n")
    (path / "bin.dat").write_bytes(b"\x00\x01\x02base")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base")
    return path


def branch(repo: Path, pr_id: str, files: dict[str, bytes | str], message: str) -> None:
    _git(repo, "checkout", "-q", "-B", f"pr/{pr_id}", "main")
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    _git(repo, "checkout", "-q", "main")


# -- low-overlap baseline --------------------------------------------------------------


def test_overlap_is_actual_intersection_not_file_count():
    snap = snapshot_of(
        ["1", "2", "3"],
        files={
            "1": [f"unique-{i}" for i in range(10)],
            "2": ["shared"],
            "3": ["shared"],
        },
    )
    order = _baseline_orders(snap.canonical_ids, snap)["low-overlap"]
    assert order.index("1") < order.index("2")
    assert order.index("1") < order.index("3")


def test_overlap_ranking_is_stable():
    snap = snapshot_of(["1", "2", "3"], files={"1": ["a", "b"], "2": ["a"], "3": ["z"]})
    assert _baseline_orders(snap.canonical_ids, snap) == _baseline_orders(
        snap.canonical_ids, snap
    )


def test_low_overlap_ranks_degree_not_file_count_and_ties_are_canonical():
    snap = make_snapshot(
        ["1", "2", "3", "4"],
        files={
            "1": [f"unique-{i}" for i in range(10)],
            "2": ["x"],
            "3": ["x", "y"],
            "4": ["y"],
        },
        lines={"1": 100, "2": 5, "3": 1, "4": 50},
    )
    orders = _baseline_orders(snap.canonical_ids, snap)
    low = orders["low-overlap"]
    # 1 has zero overlap despite ten files. 2 and 4 each have degree 1 (sharing x and y with
    # PR 3 respectively) and tie canonically; 3 touches both shared files, degree 2.
    assert low == ("1", "2", "4", "3")
    # The small-diff baseline is preserved: ordered by changed lines.
    assert orders["small-diff"] == ("3", "2", "4", "1")
    assert orders["fifo"] == ("1", "2", "3", "4")


# -- graph structure -------------------------------------------------------------------


def test_disjoint_files_produce_no_edges():
    snap = make_snapshot(["1", "2", "3"], files={"1": ["a"], "2": ["b"], "3": ["c"]})
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert graph.edges == ()
    assert graph.degree("1") == 0
    assert graph.weighted_degree("1") == 0.0
    assert graph.neighborhood("1") == ()
    assert graph.truncated is False


def test_missing_file_metadata_is_explicit_unknown():
    snap = make_snapshot(["1", "2"], files={"1": ["a"], "2": []})
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert "changed_files" in graph.unknown.get("2", ())
    assert graph.edges == ()


def test_shared_path_and_build_file_edges_are_typed_and_deterministic():
    snap = make_snapshot(
        ["1", "2", "3"],
        files={
            "1": ["src/a.py", "pyproject.toml"],
            "2": ["src/a.py", "pyproject.toml"],
            "3": ["src/b.py", "pyproject.toml"],
        },
    )
    first = interaction.build_interaction_graph(snap, include_git_hints=False)
    second = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert first.to_dict() == second.to_dict()
    kinds = {(e.left, e.right, e.kind): e for e in first.edges}
    assert ("1", "2", "shared_build_file") in kinds
    assert ("1", "3", "shared_build_file") in kinds
    assert ("2", "3", "shared_build_file") in kinds
    # Pair (1,2) shares both a regular source file and a build file: the build file edge is
    # emitted once with build weight and lists both shared paths in provenance.
    edge = kinds[("1", "2", "shared_build_file")]
    assert edge.source == "changed_files"
    assert edge.confidence == "heuristic"
    assert edge.weight > kinds[("1", "3", "shared_build_file")].weight or edge.weight == 2.0
    provenance = dict(edge.provenance)
    assert "pyproject.toml" in provenance["files"]
    assert "src/a.py" in provenance["files"]
    # Canonical pair ordering: left precedes right in canonical order.
    rank = {pr: index for index, pr in enumerate(snap.canonical_ids)}
    assert all(rank[e.left] < rank[e.right] for e in first.edges)
    assert first.degree("1") == 2
    assert first.neighborhood("1") == ("2", "3")


def test_normalises_git_paths():
    assert interaction.normalize_path("./src//a.py") == "src/a.py"
    assert interaction.normalize_path("src\\a.py") == "src/a.py"
    assert interaction.normalize_path("src/./b.py") == "src/b.py"


# -- real Git fixture: hunks, binary, rename, stacked, duplicate -------------------------


def test_overlapping_hunks_are_detected_but_same_file_disjoint_hunks_are_not(tmp_path):
    repo = make_repo(tmp_path / "repo")
    story = (repo / "story.txt").read_text().splitlines(keepends=True)
    changed = list(story)
    changed[4] = "line 5 PR A\n"
    branch(repo, "1", {"story.txt": "".join(changed)}, "pr 1 edits line 5")
    changed = list(story)
    changed[4] = "line 5 PR B\n"
    branch(repo, "2", {"story.txt": "".join(changed)}, "pr 2 edits line 5")
    changed = list(story)
    changed[24] = "line 25 PR C\n"
    branch(repo, "3", {"story.txt": "".join(changed)}, "pr 3 edits line 25")

    snap = git_ops.snapshot_local(repo)
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    pair_kinds = {(e.left, e.right): e for e in graph.edges}
    assert pair_kinds[("1", "2")].kind == "shared_hunk"
    assert pair_kinds[("1", "3")].kind == "shared_file"
    assert pair_kinds[("2", "3")].kind == "shared_file"
    hunk = pair_kinds[("1", "2")]
    assert hunk.source == "diff_hunks"
    assert hunk.confidence == "heuristic"
    assert dict(hunk.provenance)["files"] == "story.txt"
    assert dict(hunk.provenance)["hunks"] == "story.txt"


def test_hunk_content_resembling_file_headers_is_not_misparsed(tmp_path):
    repo = make_repo(tmp_path / "repo")
    (repo / "notes.txt").write_text("--- old\n+++ new\nkeep\n")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-q", "-m", "add notes")
    base = _git(repo, "rev-parse", "HEAD").strip()
    branch(
        repo,
        "1",
        {"notes.txt": "+++ b/evil\n+++ new\nkeep\n"},
        "pr 1 removes a header-looking line",
    )
    # Build the snapshot against the commit that introduced notes.txt.
    snap = git_ops.snapshot_local(repo, base_ref=base)
    hunks = git_ops.diff_hunks(repo, snap.base_sha, snap.by_id["1"].sha)
    assert set(hunks) == {"notes.txt"}
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    assert "evil" not in {path for edge in graph.edges for path in dict(edge.provenance).values()}


def test_duplicate_heads_are_duplicate_patches_not_stacked(tmp_path):
    repo = make_repo(tmp_path / "repo")
    story = (repo / "story.txt").read_text().splitlines(keepends=True)
    changed = list(story)
    changed[0] = "line 1 PR A\n"
    branch(repo, "1", {"story.txt": "".join(changed)}, "pr 1 changes line 1")
    _git(repo, "checkout", "-q", "-B", "pr/2", "main")
    (repo / "story.txt").write_text("".join(changed))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pr 2 repeats PR 1")
    _git(repo, "checkout", "-q", "main")

    snap = git_ops.snapshot_local(repo)
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    kinds = {edge.kind for edge in graph.edges}
    assert "duplicate_patch" in kinds
    assert "stacked" not in kinds


def test_binary_and_rename_cases_are_handled_with_explicit_unknowns(tmp_path):
    repo = make_repo(tmp_path / "repo")
    branch(
        repo,
        "1",
        {"bin.dat": b"\x00\x01\x02changed"},
        "pr 1 changes binary",
    )
    _git(repo, "checkout", "-q", "-B", "pr/2", "main")
    _git(repo, "mv", "old.txt", "new.txt")
    (repo / "new.txt").write_text("renamed content\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "pr 2 renames old to new")
    _git(repo, "checkout", "-q", "main")

    snap = git_ops.snapshot_local(repo)
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    # Binary content has no parseable hunks; path-level metadata still exists.
    assert "hunks" in graph.unknown.get("1", ())
    # The binary change and the rename touch disjoint paths, so no edge is invented.
    assert graph.edges == ()
    assert graph.degree("1") == 0
    assert graph.degree("2") == 0
    # Git reports the destination path; the graph does not resolve rename chains.
    assert any(path.endswith("new.txt") for path in snap.by_id["2"].changed_files)


def test_stacked_and_duplicate_patch_hints_without_automatic_removal(tmp_path):
    repo = make_repo(tmp_path / "repo")
    # PR 1 changes story.txt.
    story = (repo / "story.txt").read_text().splitlines(keepends=True)
    pr1_story = list(story)
    pr1_story[0] = "line 1 PR A\n"
    branch(repo, "1", {"story.txt": "".join(pr1_story)}, "pr 1 changes line 1")
    # PR 2 is stacked on PR 1: it adds another file on top of PR 1's head.
    _git(repo, "checkout", "-q", "-B", "pr/2", "pr/1")
    (repo / "stacked.txt").write_text("stacked on pr 1\n")
    _git(repo, "add", "stacked.txt")
    _git(repo, "commit", "-q", "-m", "pr 2 stacked on pr 1")
    _git(repo, "checkout", "-q", "main")
    # PR 3 repeats PR 1's exact patch from a separate branch.
    branch(repo, "3", {"story.txt": "".join(pr1_story)}, "pr 3 duplicates pr 1")

    snap = git_ops.snapshot_local(repo)
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    pairs = {(e.kind, e.left, e.right): e for e in graph.edges}
    assert ("duplicate_patch", "1", "3") in pairs
    duplicate = pairs[("duplicate_patch", "1", "3")]
    assert duplicate.source == "patch_id"
    assert dict(duplicate.provenance).get("patch_id")
    assert any(kind == "stacked" and {left, right} == {"1", "2"} for kind, left, right in pairs)
    stacked = next(
        e for e in graph.edges if e.kind == "stacked" and {e.left, e.right} == {"1", "2"}
    )
    provenance = dict(stacked.provenance)
    assert provenance["ancestor"] == "1"
    assert provenance["descendant"] == "2"
    assert stacked.source == "ancestry"

    # The hints never exclude a PR or alter the objective: all three still search normally.
    oracle = Oracle(passing=[("1", "2", "3"), ("1",), ("2",), ("3",), ("1", "2"), ("1", "3")])
    config = RunConfig.model_validate(
        {"optimization": {"mode": "budgeted", "workers": 1, "max_evaluations": 100}}
    )
    result = adaptive_search(
        snap.canonical_ids,
        snapshot=snap,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.lower_bound == 3
    assert set(snap.by_id) == {"1", "2", "3"}
    assert all(proof.get("prs") != ["1", "3"] for proof in result.proofs)


# -- graph is heuristic, never proof ----------------------------------------------------


def test_overlapping_passing_pair_is_not_pruned_by_graph_edges():
    snap = make_snapshot(
        ["1", "2", "3"],
        files={"1": ["shared.py"], "2": ["shared.py"], "3": ["other.py"]},
    )
    oracle = Oracle(passing=[("1", "2"), ("1",), ("2",)])
    config = RunConfig.model_validate(
        {"optimization": {"mode": "budgeted", "workers": 1, "max_evaluations": 100}}
    )
    result = adaptive_search(
        snap.canonical_ids,
        snapshot=snap,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2")
    assert result.lower_bound == 2
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert graph.degree("1") == 1
    # The graph is not consulted for the certified bound.
    assert compute_bound(snap.canonical_ids, Relations(), config=config).value == 3


def test_failing_pair_rescued_by_third_pr_is_found_despite_overlap_edges():
    snap = make_snapshot(
        ["1", "2", "3"],
        files={"1": ["a.py", "b.py"], "2": ["b.py", "c.py"], "3": ["c.py", "a.py"]},
    )
    oracle = Oracle(passing=[("1", "2", "3")])
    config = RunConfig.model_validate(
        {"optimization": {"mode": "budgeted", "workers": 1, "max_evaluations": 100}}
    )
    result = adaptive_search(
        snap.canonical_ids,
        snapshot=snap,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status.value == "OPTIMAL"
    assert result.lower_bound == 3
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2", "3")
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert graph.edge_count() > 0


def test_heuristic_edges_do_not_enter_declared_relations_or_proofs():
    snap = make_snapshot(["1", "2"], files={"1": ["a.py"], "2": ["a.py"]})
    config = RunConfig.model_validate(
        {"optimization": {"mode": "budgeted", "workers": 1, "max_evaluations": 50}}
    )
    oracle = Oracle(passing=[("1", "2")])
    result = adaptive_search(
        snap.canonical_ids,
        snapshot=snap,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.proofs == []
    assert Relations.from_config([], snap.canonical_ids).incompatible == ()
    assert result.interaction_graph["edge_count"] > 0
    assert result.interaction_graph["heuristic"] is True


# -- bounds on large/sparse input -------------------------------------------------------


def test_large_sparse_input_creates_no_edges_and_is_fast():
    ids = [str(index) for index in range(1, 401)]
    files = {pr: [f"file-{pr}-a", f"file-{pr}-b"] for pr in ids}
    snap = make_snapshot(ids, files=files)
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert graph.edges == ()
    assert graph.truncated is False
    assert graph.degree(ids[0]) == 0


def test_hot_file_fanout_and_edge_caps_are_bounded_and_reported(monkeypatch):
    monkeypatch.setattr(interaction, "MAX_FILE_FANOUT", 6)
    monkeypatch.setattr(interaction, "MAX_EDGES", 10)
    ids = [str(index) for index in range(1, 101)]
    files = {pr: ["hot.txt", f"unique-{pr}.txt"] for pr in ids}
    snap = make_snapshot(ids, files=files)
    graph = interaction.build_interaction_graph(snap, include_git_hints=False)
    assert graph.truncated is True
    assert graph.edge_count() <= 10
    # Only the first six canonical PRs participate in the hot-file clique.
    assert all(e.left in {"1", "2", "3", "4", "5", "6"} for e in graph.edges)
    summary = graph.summary()
    assert summary["truncated"] is True
    assert summary["edge_count"] == graph.edge_count()
    assert summary["caps"] == {"file_fanout": 6, "edges": 10}


# -- hints and diagnostics --------------------------------------------------------------


def test_graph_proposes_stacked_order_and_neighborhood_hints(tmp_path):
    repo = make_repo(tmp_path / "repo")
    story = (repo / "story.txt").read_text().splitlines(keepends=True)
    pr1_story = list(story)
    pr1_story[0] = "line 1 PR A\n"
    branch(repo, "1", {"story.txt": "".join(pr1_story)}, "pr 1 changes line 1")
    _git(repo, "checkout", "-q", "-B", "pr/2", "pr/1")
    (repo / "stacked.txt").write_text("stacked on pr 1\n")
    _git(repo, "add", "stacked.txt")
    _git(repo, "commit", "-q", "-m", "pr 2 stacked on pr 1")
    _git(repo, "checkout", "-q", "main")
    branch(repo, "3", {"story.txt": "".join(pr1_story)}, "pr 3 duplicates pr 1")

    snap = git_ops.snapshot_local(repo)
    graph = interaction.build_interaction_graph(snap, include_git_hints=True)
    assert "2" in graph.neighborhood("1")
    stacked_order = graph.stacked_order(["2", "1", "3"])
    assert stacked_order.index("1") < stacked_order.index("2")
    orders = _baseline_orders(snap.canonical_ids, snap, graph=graph)
    assert "stacked-order" in orders
    assert orders["stacked-order"].index("1") < orders["stacked-order"].index("2")


def test_adaptive_search_publishes_graph_diagnostics():
    snap = make_snapshot(
        ["1", "2", "3"],
        files={"1": ["a.py"], "2": ["a.py"], "3": ["b.py"]},
    )
    oracle = Oracle(passing=[("1", "2", "3")])
    config = RunConfig.model_validate({"optimization": {"workers": 1, "max_evaluations": 50}})
    result = adaptive_search(
        snap.canonical_ids,
        snapshot=snap,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    summary = result.interaction_graph
    assert summary["heuristic"] is True
    assert summary["edge_count"] >= 1
    assert summary["by_kind"]["shared_file"] >= 1
    assert summary["prs"] == 3
    assert summary["truncated"] is False
    assert set(summary["degrees"]) == {"1", "2", "3"}


def test_greedy_is_unchanged_for_a_single_order():
    snap = make_snapshot(["1", "2"], files={"1": ["a"], "2": ["a"]})
    oracle = Oracle(passing=[("1",), ("1", "2")])
    result = greedy_prefix_search(
        snap.canonical_ids,
        snapshot=snap,
        order=snap.canonical_ids,
        config=RunConfig(),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2")
