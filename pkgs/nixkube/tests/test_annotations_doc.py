# SPDX-License-Identifier: Apache-2.0
"""``docs/annotations.md`` names every annotation, volume attribute and node label in the code.

It does not check what the page says about each name, nor the ``nixkube/<target>`` annotations, which
``nri/annotations.py`` builds from the container's name.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

import src

NAME = re.compile(r"^[A-Z_]*(ANNOTATION|ATTRIBUTE|LABEL|PREFIX)$")
QUOTED = re.compile(r"`([^`\n]+)`")
GROUP = "nixkube.nixidae.org"


def constants(source: str) -> set[str]:
    """The value of each module-level constant whose name says what it holds. A prefix counts when it is nixkube's."""
    found: set[str] = set()
    for node in ast.parse(source).body:
        match node:
            case (
                ast.Assign(targets=[ast.Name(id=name)], value=value)
                | ast.AnnAssign(target=ast.Name(id=name), value=value)
            ):
                pass
            case _:
                continue
        if not NAME.match(name):
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            found.add(value.value)
        elif isinstance(value, ast.JoinedStr):
            parts = (part.value if isinstance(part, ast.Constant) else GROUP for part in value.values)
            found.add("".join(str(part) for part in parts))
    return {value for value in found if value[-1].isalnum() or value.startswith(GROUP)}


def undocumented(names: set[str], page: str) -> list[str]:
    """Each name that no code span of the page starts with."""
    spans = QUOTED.findall(page)
    return sorted(name for name in names if not any(s == name or s.startswith((f"{name}:", name + "C")) for s in spans))


def test_the_scanner_reads_both_ways() -> None:
    source = 'A_ANNOTATION: Final = "g/a"\nB_ATTRIBUTE = "b"\nC_PREFIX = f"{GROUP}/c."\nOTHER = "x"\n'
    assert constants(source) == {"g/a", "b", f"{GROUP}/c."}
    assert undocumented({"g/a", "b"}, "`g/a` and b") == ["b"]
    assert undocumented({f"{GROUP}/c."}, f"`{GROUP}/c.CONTAINER`") == []


def test_the_page_names_every_constant() -> None:
    page = os.environ.get("NIXKUBE_ANNOTATIONS_PAGE")
    if page is None:
        pytest.fail("NIXKUBE_ANNOTATIONS_PAGE is not set: run the suite through nix/tests.nix or the dev shell")
    root = Path(src.__file__).parent
    names = set().union(*(constants(path.read_text(encoding="utf-8")) for path in root.rglob("*.py")))
    assert f"{GROUP}/result" in names
    assert undocumented(names, Path(page).read_text(encoding="utf-8")) == []
