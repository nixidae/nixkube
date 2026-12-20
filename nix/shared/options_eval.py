"""Print the JSON of the Nix file named on the command line, evaluated with huggorm.

options-json.nix runs this. Nothing is built: `to_json` only reads.
"""

from __future__ import annotations

import sys

import huggorm


def main() -> None:
    state = huggorm.EvalState(huggorm.Store("dummy://?read-only=false"))
    sys.stdout.write(state.eval_file(sys.argv[1]).to_json())


if __name__ == "__main__":
    main()
