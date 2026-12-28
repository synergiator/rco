"""Validate comparisons and print Markdown. Supply all JSONL shards of one cohort."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path
from statistics import mean, median


def paired(paths: list[Path]) -> dict:
    panels = defaultdict(dict)
    for path in paths:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                row = json.loads(line)
                key = (row["track"], row["density"], row["n"], row["policy"], row["seed"])
                method = row["method"]
                panel = panels[key]
                if method in panel:
                    raise ValueError(f"Duplicate observation for {key} {method}")
                if (
                    not row["size"]
                    == len(row["selected"])
                    == row["lower"]
                    <= row["upper"]
                    <= row["n"]
                ):
                    raise ValueError(f"Inconsistent bounds for {key} {method}")
                if row["logical"] != row["physical"] + row["cache_hits"]:
                    raise ValueError(f"Unexpected replay or accounting error for {key} {method}")
                if row["track"] == "git" and (
                    bool(row["size"]) != row["verified"] or bool(row["commit"]) != row["verified"]
                ):
                    raise ValueError(f"Missing Git verification for {key} {method}")
                if method != "exact" and row["logical"] > row["budget"]:
                    raise ValueError(f"Over budget for {key} {method}")
                panel[method] = row
    if not panels:
        raise ValueError("The input contains no measurements")
    expected = set().union(*(set(panel) - {"exact"} for panel in panels.values()))
    for key, panel in panels.items():
        if set(panel) - {"exact"} != expected:
            raise ValueError(f"Unpaired strategies for {key}")
        for field in ("snapshot", "ordering", "python", "git", "budget"):
            if len({r[field] for m, r in panel.items() if m != "exact" or field != "budget"}) > 1:
                raise ValueError(f"Unpaired {field} for {key}")
        ref = panel.get("exact")
        if ref and (
            ref["status"] != "OPTIMAL"
            or any(not row["lower"] <= ref["size"] <= row["upper"] for row in panel.values())
        ):
            raise ValueError(f"Reference disagreement for {key}")
    return dict(sorted(panels.items()))


def summary(panels: dict) -> None:
    print(f"Compared {len(panels)} paired cases. Missing candidates count as zero.\n")
    print("| Method | Mean PRs | No candidate | Median seconds |")
    print("| --- | ---: | ---: | ---: |")
    methods = sorted(set(next(iter(panels.values()))) - {"exact"})
    sizes = {}
    for method in methods:
        rows = [panel[method] for panel in panels.values()]
        sizes[method] = values = [r["size"] for r in rows]
        seconds = median(r["seconds"] for r in rows)
        print(f"| {method} | {mean(values):.2f} | {values.count(0)} | {seconds:.4f} |")
    comparisons = []
    for tree in ("mcts", "mcts_alns", "mcts_halving"):
        for control in ("alns", tree.replace("mcts", "flat")):
            if tree in sizes and control in sizes:
                deltas = [a - b for a, b in zip(sizes[tree], sizes[control], strict=True)]
                comparisons.append(
                    f"| {tree} | {control} | {sum(d > 0 for d in deltas)} | "
                    f"{deltas.count(0)} | {sum(d < 0 for d in deltas)} |"
                )
    if comparisons:
        print("\n| Tree method | Control | Wins | Ties | Losses |")
        print("| --- | --- | ---: | ---: | ---: |")
        print("\n".join(comparisons))
    if all("exact" in panel for panel in panels.values()):
        methods = ["exact", *methods]
    print("\n### Candidate sizes\n")
    headings = ["Density", "PRs", "Policy", "Seeds", *methods]
    print("| " + " | ".join(headings) + " |")
    print("| " + " | ".join(["---"] * len(headings)) + " |")
    groups = defaultdict(list)
    for key, panel in panels.items():
        groups[key[1:-1]].append(panel)
    for (density, n, policy), sample in groups.items():
        cells = [f"{mean(p[m]['size'] for p in sample):.2f}" for m in methods]
        print(f"| {density} | {n} | {policy} | {len(sample)} | " + " | ".join(cells) + " |")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    summary(paired(parser.parse_args().paths))


if __name__ == "__main__":
    main()
