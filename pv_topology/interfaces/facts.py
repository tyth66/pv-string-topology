"""Inspect an original PDF or diagnose a drawing-facts/1 candidate without publishing."""
import argparse
import json
from pathlib import Path

from pv_topology.workflow.fact_validation import DrawingInventory, diagnose


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path)
    parser.add_argument("facts", nargs="?", type=Path)
    parser.add_argument("--scope", help="String or series/connection relation ID")
    parser.add_argument("--previous", type=Path, help="Earlier candidate to validate under the same scope")
    args = parser.parse_args()
    if (args.scope is not None or args.previous) and not args.facts:
        parser.error("--scope and --previous require a candidate file")
    inventory = DrawingInventory.from_bytes(args.pdf.read_bytes())
    if not args.facts:
        print(json.dumps(inventory.manifest()))
        return 0
    report = diagnose(args.facts.read_bytes(), context=inventory, scope=args.scope,
                      previous=args.previous.read_bytes() if args.previous else None)
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report["summary"]["blocking"]))


if __name__ == "__main__":
    raise SystemExit(main())
