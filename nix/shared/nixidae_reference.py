"""References read from the code: Nix functions, their arguments, and command lines.

nixidae/nixidae#1982. ``nix-functions`` renders the doc comments (``/** */``)
of a Nix file, the form nixdoc reads. ``argparse`` renders a parser. Each
writes one section per function or command, so a page needs a title and
nothing else. ``nix-arguments`` renders the doc comment of each argument of a
function, or of each key of an attribute set, as a definition list::

    ```{nix-functions} ../steps.nix
    :prefix: steps.
    :names: checkout installNix
    ```

    ```{nix-arguments} ../lib/rust/default.nix
    :of: cargo
    :skip: pkgs
    ```

    ```{argparse} pynixd.__main__:build_parser
    :prog: pynixd
    ```

A name or an argument with no doc comment, and a command with no help, fail
the build.
"""

from __future__ import annotations

import argparse
import importlib
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final

from docutils.parsers.rst import directives
from sphinx.util.docutils import SphinxDirective

if TYPE_CHECKING:
    from collections.abc import Iterator

    from docutils.nodes import Node
    from sphinx.application import Sphinx

HEADING: Final = re.compile(r"^#+ +(.+)$", re.MULTILINE)
FENCE: Final = re.compile(r"^(```.*?^```)", re.MULTILINE | re.DOTALL)
# What `--help` prints where the parser suppresses the argument.
SUPPRESSED: Final = argparse.SUPPRESS
#: A longer choice list goes to the help text: a table column does not wrap it.
LONGEST_CHOICES: Final = 40
#: A longer default is a computation, and the doc comment says what it gives.
LONGEST_DEFAULT: Final = 60
NIX_TOKEN: Final = re.compile(
    r"""(?P<doc>/\*\*.*?\*/)|(?P<comment>/\*.*?\*/|\#[^\n]*)
    |(?P<string>"(?:\\.|[^"\\])*"|''.*?''(?![$'\\]))
    |(?P<open>[{(\[])|(?P<close>[})\]])|(?P<other>.)""",
    re.DOTALL | re.VERBOSE,
)


def doc_comment(source: str, name: str | None) -> str | None:
    """The text of the doc comment before ``name =``, or of the file's first one.

    A file that is one function has its comment before the function, with no
    name to look for.
    """
    comment = r"/\*\*(?P<text>(?:(?!\*/).)*)\*/"
    after = rf"\s*{re.escape(name)}\s*=" if name is not None else ""
    found = re.search(comment + after, source, re.DOTALL)
    return textwrap.dedent(found["text"].strip("\n")).strip() if found else None


def without_headings(text: str) -> str:
    """The comment's ``# Example`` headings as bold lines: the page has the headings."""
    parts = FENCE.split(text)
    return "".join(part if index % 2 else HEADING.sub(r"**\1**", part) for index, part in enumerate(parts))


@dataclass(frozen=True, slots=True)
class Member:
    """One argument of a function pattern, or one key of an attribute set."""

    name: str
    #: The source text of the default, or of the value.
    value: str | None
    doc: str | None


def _binding_end(source: str, of: str | None) -> int:
    """The offset after ``of =``: 0 without *of*, the end of *source* when no line binds it."""
    if of is None:
        return 0
    found = re.search(rf"^\s*{re.escape(of)}\s*=\s*", source, re.MULTILINE)
    return len(source) if found is None else found.end()


def members(source: str, of: str | None) -> list[Member]:
    """The entries of the braces after ``of =``, or of the file's first ones.

    A pattern separates its entries with ``,`` and names a default after
    ``?``. An attribute set has ``;`` and ``=``.
    """
    entries: list[Member] = []
    depth = 0
    text = ""
    doc: str | None = None
    # A default may hold `let a = b; in c`, so the first mark decides which braces these are.
    separator = assignment = ""
    for token in NIX_TOKEN.finditer(source, _binding_end(source, of)):
        kind, word = token.lastgroup, token[0]
        if kind == "close":
            depth -= 1
        if depth == 1 and not separator and word in {",", "?", "="}:
            separator, assignment = (";", "=") if word == "=" else (",", "?")
        if (depth == 1 and word == separator) or (depth == 0 and kind == "close"):
            name, _, value = re.sub(r"\s+", " ", text).strip().partition(assignment)
            if name and name != "...":
                entries.append(Member(name.strip(), value.strip() or None, doc))
            text, doc = "", None
            if depth == 0:
                break
        elif depth == 1 and kind == "doc":
            doc = textwrap.dedent(word[3:-2].strip("\n")).strip()
        elif depth >= 1 and kind not in {"doc", "comment"}:
            text += word
        if kind == "open":
            depth += 1
    return entries


class NixArgumentsDirective(SphinxDirective):
    """A definition list of the arguments of a Nix function, from their doc comments."""

    required_arguments = 1
    option_spec: ClassVar[dict[str, object]] = {
        # The binding that holds the function or the set; the file's first without it.
        "of": directives.unchanged_required,
        # Arguments that a caller does not pass.
        "skip": directives.unchanged_required,
        # What precedes the text of a value: `default` for an argument.
        "value": directives.unchanged_required,
    }

    def run(self) -> list[Node]:
        _, absolute = self.env.relfn2path(self.arguments[0])
        path = Path(absolute)
        self.env.note_dependency(path)
        skipped = set(self.options.get("skip", "").split())
        entries = members(path.read_text(), self.options.get("of"))
        if not entries:
            raise self.error(f"{path.name}: no arguments of {self.options.get('of', 'the file')}")
        if unknown := skipped - {entry.name for entry in entries}:
            raise self.error(f"{path.name}: `skip` names {sorted(unknown)}, which it does not take")
        text = ""
        for entry in entries:
            if entry.name in skipped:
                continue
            if entry.doc is None:
                raise self.error(f"{path.name}: no doc comment for {entry.name}")
            value = "required"
            if entry.value is not None:
                short = len(entry.value) <= LONGEST_DEFAULT
                value = f"{self.options.get('value', 'default')} `{entry.value}`" if short else "computed default"
            body = textwrap.indent(without_headings(entry.doc), "  ").strip()
            text += f"`{entry.name}` ({value})\n: {body}\n\n"
        return self.parse_text_to_nodes(text)


class NixFunctionsDirective(SphinxDirective):
    """A section for each named function of a Nix file, from its doc comment."""

    required_arguments = 1
    option_spec: ClassVar[dict[str, object]] = {
        "names": directives.unchanged_required,
        "prefix": directives.unchanged,
        # The name of a file that is one function.
        "function": directives.unchanged_required,
    }

    def run(self) -> list[Node]:
        _, absolute = self.env.relfn2path(self.arguments[0])
        path = Path(absolute)
        self.env.note_dependency(path)
        source = path.read_text()
        wanted: list[tuple[str, str | None]]
        if function := self.options.get("function"):
            wanted = [(function, None)]
        else:
            prefix = self.options.get("prefix", "")
            wanted = [(f"{prefix}{name}", name) for name in self.options["names"].split()]
        text = ""
        for title, name in wanted:
            comment = doc_comment(source, name)
            if comment is None:
                raise self.error(f"{path.name}: no doc comment for {title}")
            text += f"## `{title}`\n\n{without_headings(comment)}\n\n"
        return self.parse_text_to_nodes(text, allow_section_headings=True)


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _prose(text: str) -> str:
    """Plain help text as Markdown: ``<nixpkgs>`` is no tag. A code span stays."""
    parts = re.split(r"(`[^`]*`)", text)
    return "".join(part if part.startswith("`") else re.sub(r"([<*\[])", r"\\\1", part) for part in parts)


def _choices(action: argparse.Action) -> str:
    """``{a,b}``, or nothing for an argument that takes any value."""
    return "{" + ",".join(map(str, action.choices)) + "}" if action.choices else ""


def _spelling(action: argparse.Action) -> str:
    """What a caller types: ``--store URI``, or the positional's name."""
    if not action.option_strings:
        return str(action.metavar or action.dest)
    takes_value = action.nargs != 0
    choices = _choices(action)
    value = action.metavar or (choices if 0 < len(choices) <= LONGEST_CHOICES else action.dest.upper())
    return ", ".join(action.option_strings) + (f" {value}" if takes_value else "")


def _help(action: argparse.Action, parser: argparse.ArgumentParser) -> str:
    formatter = parser._get_formatter()  # noqa: SLF001 -- argparse has no public way to expand %(default)s
    text = formatter._expand_help(action) if action.help else ""  # noqa: SLF001 -- the same
    if action.metavar is None and action.choices and len(_choices(action)) > LONGEST_CHOICES:
        text = f"{text} One of {', '.join(f'`{choice}`' for choice in action.choices)}."
    return text


def commands(parser: argparse.ArgumentParser, prog: str, about: str | None = None, *, depth: int = 2) -> Iterator[str]:
    """The Markdown sections of a parser and of each command under it."""
    subcommands: list[tuple[str, argparse.ArgumentParser, str | None]] = []
    rows: list[str] = []
    for action in parser._actions:  # noqa: SLF001 -- argparse exposes its arguments nowhere else
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001 -- the same
            helps = {choice.dest: choice.help for choice in action._choices_actions}  # noqa: SLF001 -- the same
            # A leading underscore names a command that another program runs.
            # Lookup by name: libpynix builds a subparser on its first lookup.
            subcommands += [
                (name, action.choices[name], helps.get(name)) for name in action.choices if not name.startswith("_")
            ]
        elif not isinstance(action, argparse._HelpAction) and action.help != SUPPRESSED:  # noqa: SLF001 -- the same
            rows.append(f"| `{_cell(_spelling(action))}` | {_cell(_prose(_help(action, parser)))} |")
    text = parser.description or about
    if not text:
        raise ValueError(f"{prog} has no help")
    yield f"{'#' * min(depth, 6)} `{prog}`\n\n{_prose(textwrap.dedent(text).strip())}\n"
    if rows:
        yield "| Argument | Help |\n| --- | --- |\n" + "\n".join(rows) + "\n"
    for name, sub, sub_help in subcommands:
        # `add_parser` with no `help`, or with SUPPRESS, is a command for programs.
        if sub_help and sub_help != SUPPRESSED:
            yield from commands(sub, f"{prog} {name}", sub_help, depth=depth + 1)


class ArgparseDirective(SphinxDirective):
    """A section for each command of ``module:function``, which returns a parser."""

    required_arguments = 1
    option_spec: ClassVar[dict[str, object]] = {"prog": directives.unchanged_required}

    def run(self) -> list[Node]:
        module, _, function = self.arguments[0].partition(":")
        parser = getattr(importlib.import_module(module), function)()
        text = "\n".join(commands(parser, self.options.get("prog", parser.prog)))
        return self.parse_text_to_nodes(text, allow_section_headings=True)


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    app.add_directive("nix-functions", NixFunctionsDirective)
    app.add_directive("nix-arguments", NixArgumentsDirective)
    app.add_directive("argparse", ArgparseDirective)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
