"""Rewrite nixosOptionsDoc's CommonMark into a compact option reference.

Usage: options_compact.py OPTIONS.md > compact.md

nixpkgs' renderer turns each option's roles and markup into plain CommonMark;
this only changes the layout. The option name becomes a code heading, and
Type, Default, Example and Declared by become one MyST definition list, with
a one-line value inline instead of in a code block of its own.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Final

FIELD: Final = re.compile(r"^\*(Type|Default|Example|Declared by):\*\s*$")
HEADING: Final = re.compile(r"^## (.+)$")
LABELS: Final = {"Declared by": "Declared in"}
INLINE_LIMIT: Final = 80


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def _field_body(lines: list[str], start: int) -> tuple[list[str], int]:
    """The lines of one field's value, from `start` to the next field or heading."""
    end = start
    while end < len(lines) and not FIELD.match(lines[end]) and not HEADING.match(lines[end]):
        end += 1
    body = lines[start:end]
    while body and not body[0].strip():
        body.pop(0)
    while body and not body[-1].strip():
        body.pop()
    return body, end


def _definition(label: str, body: list[str]) -> list[str]:
    term = LABELS.get(label, label)
    if label == "Declared by":
        links = [line.strip().removeprefix("- ").strip() for line in body if line.strip()]
        return [term, f": {', '.join(links)}", ""]
    if len(body) == 3 and body[0].startswith("```") and body[2] == "```":
        value = body[1]
        if "`" not in value and len(value) <= INLINE_LIMIT:
            return [term, f": `{value}`", ""]
    if len(body) == 1 and not body[0].startswith("```"):
        return [term, f": {body[0].strip()}", ""]
    # markdown-it's deflist: the value starts on the `:` line, and the lines
    # after it are indented by four spaces.
    return [term, f":   {body[0]}", *(f"    {line}" if line else "" for line in body[1:]), ""]


def compact(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if heading := HEADING.match(line):
            out.append(f"## `{_unescape(heading.group(1))}`")
            i += 1
        elif field := FIELD.match(line):
            body, i = _field_body(lines, i + 1)
            out.extend(_definition(field.group(1), body))
        else:
            out.append(line)
            i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip() + "\n"


def main() -> None:
    sys.stdout.write(compact(Path(sys.argv[1]).read_text()))


if __name__ == "__main__":
    main()
