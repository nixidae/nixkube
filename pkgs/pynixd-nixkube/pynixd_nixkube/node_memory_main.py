"""`pynixd machine-memory` in the pod of a node builder, whose environment has no `pynixd` command."""

from __future__ import annotations

import sys

from pynixd.__main__ import build_parser


def main() -> None:
    command = "machine-memory"
    args = build_parser([command]).parse_args([command, *sys.argv[1:]])
    args.func(args)
