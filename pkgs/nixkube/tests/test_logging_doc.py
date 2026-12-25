# SPDX-License-Identifier: Apache-2.0
"""``docs/logging.md`` lists every logger of the node program, and no other.

It does not check what the page says about each logger, nor a name that the code puts together: the CSI and NRI
error handlers name one after each request.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from typing import Final

import pytest

import src

ROW = re.compile(r"^\| `(nixkube[a-z_.]*)` \|", re.MULTILINE)

NOT_ON_A_NODE: Final = {
    "nixkube.bundles": "bundle_controller.py is a program of its own, which reads no logging.json",
    "nixkube.nixos_rollout": "nixos_rollout.py is a program of its own, which reads no logging.json",
}


def loggers(source: str) -> set[str]:
    """Each literal name that *source* gives to ``get_logger``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.Call(
                func=ast.Attribute(attr="get_logger") | ast.Name(id="get_logger"),
                args=[ast.Constant(value=str(name)), *_],
            ):
                found.add(name)
    return found


def test_the_scanner_reads_both_ways() -> None:
    source = (
        'a = structlog.get_logger("nixkube.a")\ndef f():\n    get_logger("nixkube.b").bind(x=1)\nget_logger(f"{a}")\n'
    )
    assert loggers(source) == {"nixkube.a", "nixkube.b"}
    assert ROW.findall("| `nixkube.a` | x |\ntext `nixkube.b`\n| Logger | `nixkube.c` |") == ["nixkube.a"]


def test_the_page_lists_each_logger_of_a_node() -> None:
    page = os.environ.get("NIXKUBE_LOGGING_PAGE")
    if page is None:
        pytest.fail("NIXKUBE_LOGGING_PAGE is not set: run the suite through nix/tests.nix or the dev shell")
    root = Path(src.__file__).parent
    names = set().union(*(loggers(path.read_text(encoding="utf-8")) for path in root.rglob("*.py")))
    assert NOT_ON_A_NODE.keys() <= names
    rows = ROW.findall(Path(page).read_text(encoding="utf-8"))
    assert sorted(rows) == sorted(names - NOT_ON_A_NODE.keys())
