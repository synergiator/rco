from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from rco.benchmarks.api import ROOT, run_manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rco-benchmark")
    parser.add_argument("--manifest", default=None, help="manifest path")
    parser.add_argument("--output-dir", default="benchmark-results/smoke")
    parser.add_argument("--full", action="store_true", help="opt in to the full suite manifest")
    parser.add_argument("--bulkpr", action="store_true", help="use the local BulkPR adapter")
    parser.add_argument("--adapter", default=None, choices=["bulkpr"])
    parser.add_argument("--json", action="store_true", help="emit the complete report JSON")
    args = parser.parse_args(argv)
    opt_in = args.bulkpr or args.adapter == "bulkpr"
    if opt_in and not args.manifest:
        print("rco benchmark: --bulkpr requires --manifest with a local fixture manifest",
              file=sys.stderr)
        return 2
    if args.manifest:
        manifest_path = Path(args.manifest)
    else:
        name = "full_manifest.json" if args.full else "smoke_manifest.json"
        manifest_path = ROOT / "benchmarks" / name
    if not manifest_path.is_file():
        print(f"rco benchmark: manifest not found: {manifest_path}", file=sys.stderr)
        return 2
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if opt_in and isinstance(manifest, dict) and "adapter" not in manifest:
            manifest["adapter"] = "bulkpr"
        report = run_manifest(manifest, output_dir=Path(args.output_dir))
    except (OSError, ValueError) as exc:
        print(f"rco benchmark: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        provenance = report.get("provenance", {})
        print(f"benchmark {provenance.get('suite', '')}: results={len(report['results'])} "
              f"cache={provenance.get('cache_mode')} hits={provenance.get('cache_hits')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
