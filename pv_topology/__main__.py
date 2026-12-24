"""Run drawing tools against a local task workspace. Arguments are a JSON object."""

import argparse
from inspect import signature
import json
from pathlib import Path

from . import tools
from .interfaces.operations import _compact_discovery


OPERATIONS = (
    tools.discover, tools.view_unit, tools.query_primitives, tools.classify_units, tools.calibrate_region,
    tools.plan_regions, tools.trial_regions, tools.read_trial, tools.merge_regions, tools.match_candidate,
    tools.compile_candidate, tools.validate_candidate, tools.read_candidate, tools.extract, tools.read_artifact,
    tools.compare_mppts,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Task workspace")
    commands = parser.add_subparsers(required=True)
    for function in OPERATIONS:
        params = list(signature(function).parameters)[1:]
        if function is tools.view_unit:
            params.append("output")
        command = commands.add_parser(function.__name__, help=function.__doc__, description=function.__doc__)
        command.add_argument("arguments", type=json.loads, help="JSON fields: " + ", ".join(params))
        command.add_argument("--root", type=Path, default=argparse.SUPPRESS)
        command.set_defaults(operation=function)
    args = parser.parse_args()
    store = tools.TaskStore(args.root)
    if args.operation is tools.view_unit:
        target = store.root / args.arguments.pop("output", "view.png")
        data, result = tools.view_unit(store, **args.arguments)
        target.write_bytes(data)
        result["output"] = str(target)
    else:
        result = args.operation(store, **args.arguments)
        if args.operation is tools.discover:
            result = _compact_discovery(result)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
