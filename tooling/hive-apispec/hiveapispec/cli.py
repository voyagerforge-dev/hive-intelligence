"""The `hiveapispec` command."""
from __future__ import annotations

import argparse
import json
import sys
from importlib.metadata import version

from hiveapispec.model import SpecError
from hiveapispec.run import RunError, build, check


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hiveapispec",
        description="Catalogue API specifications (OpenAPI 3, JSON Schema, XSD, WSDL, Postman) "
                    "into OKF records, with no model.")
    parser.add_argument("--version", action="version",
                        version=f"hiveapispec {version('vf-hive-apispec')}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("build", "build the records and run the gate"),
                       ("check", "run the round-trip check on built records")):
        command = commands.add_parser(name, help=text)
        command.add_argument("--src", required=True, help="folder of specification files")
        command.add_argument("--out", required=True,
                             help="folder that receives the db/ record tier")
        command.add_argument("--plugin", help="Python file with the rules of one corpus")
        if name == "build":
            command.add_argument("--product", required=True,
                                 help="product the specifications belong to")
            command.add_argument("--id-prefix",
                                 help="record id of --out below concepts/ (default "
                                      "<product>/api)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "build":
            result = build(args.src, args.out, args.product, id_prefix=args.id_prefix,
                           plugin_path=args.plugin).summary()
        else:
            result = {**check(args.src, args.out, plugin_path=args.plugin).counts,
                      "round_trip": "passed"}
    except (RunError, SpecError, OSError) as refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
