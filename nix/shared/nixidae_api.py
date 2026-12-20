"""How every docs site shows a Python API: autodoc and autosummary settings, and Markdown docstrings.

The docstrings in nixidae are written as Markdown: code in single backticks, a
list straight under its paragraph, a code block by indentation alone. autodoc
reads reStructuredText, so `markdown_docstring` translates that subset first.
"""

from __future__ import annotations

import re
import typing
from typing import TYPE_CHECKING, Final

import annotationlib
from sphinx.ext import napoleon
from sphinx.ext.autodoc._dynamic import _loader

if TYPE_CHECKING:
    from collections.abc import Callable

    from sphinx.application import Sphinx
    from sphinx.config import Config

# napoleon reads the first line of these as `type: description`. Here the
# type comes from the annotation, and the colon is part of the sentence.
NO_INLINE_TYPE: Final = frozenset({"attribute", "data", "property"})

# Members a framework adds to every class built on it.
FRAMEWORK_MEMBERS: Final = frozenset({"model_config"})

# A long signature goes one parameter to a line, and fits a phone.
SIGNATURE_LENGTH: Final = 60

# napoleon reads docstrings at the default priority, 500, and must see reST.
BEFORE_NAPOLEON: Final = 400

# Single-backtick code that is not part of a role, a ``literal`` or a `link`_.
# The second group is a letter straight after the span, as in `name`s.
CODE: Final = re.compile(r"(?<![`:\w\\])`([^`\n]+)`(?![`_])(?=(\w?))")
# reST nests no markup inside bold, so code in a bold span shows as bold text.
BOLD: Final = re.compile(r"\*\*[^*]+\*\*")
CODE_TICKS: Final = re.compile(r"`([^`]+)`")
# A name Python can look up, `a.b.c`, with an optional call, `f()`.
NAME: Final = re.compile(r"~?[A-Za-z_][\w.]*")
CALL_SUFFIX: Final = "()"
LIST_ITEM: Final = re.compile(r"\s*(?:[-*+]|\d+[.)])\s")
# napoleon's sections, whose bodies are indented straight under the header.
SECTION: Final = re.compile(r"\s*[A-Z][A-Za-z ]*:\s*$")
CODE_BLOCK_INDENT: Final = 4


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _inline(text: str) -> str:
    """Markdown code spans as reST: a name becomes a link where Sphinx knows it, the rest a literal."""

    def replace(match: re.Match[str]) -> str:
        # reST takes no space at either end of a literal: `error: ` shows as `error:`.
        code = match.group(1).strip()
        if not code:
            return match.group(0)
        # reST needs an escaped space between a span and a letter after it.
        after = "\\ " if match.group(2) else ""
        name = code.removesuffix(CALL_SUFFIX)
        if NAME.fullmatch(name):
            return (f":py:obj:`{code} <{name}>`" if name != code else f":py:obj:`{code}`") + after
        return f"``{code}``{after}"

    return CODE.sub(replace, BOLD.sub(lambda match: CODE_TICKS.sub(r"\1", match.group(0)), text))


def _opens_code(line: str) -> bool:
    return line.replace("``", "").count("`") % 2 == 1


def _join_split_code(lines: list[str]) -> list[str]:
    """Join two lines that a code span crosses, as Markdown allows and reST does not."""
    out: list[str] = []
    for line in lines:
        if out and _opens_code(out[-1]) and _opens_code(line) and line.strip():
            out[-1] = f"{out[-1].rstrip()} {line.strip()}"
        else:
            out.append(line)
    return out


def markdown_docstring(lines: list[str]) -> list[str]:
    """The reST that a Markdown docstring means. Pure.

    - `code` becomes a cross-reference or a literal, so napoleon no longer
      splits a sentence at a colon inside it.
    - A list under its paragraph gets the blank line reST needs, before and after.
    - An indented block after a blank line becomes a literal block, as in Markdown.
    """
    out: list[str] = []
    # The indent a literal block's lines keep, or None outside one.
    code_indent: int | None = None
    # The indent of the current list's markers, or None outside a list.
    list_indent: int | None = None
    for line in _join_split_code(lines):
        indent = _indent(line)
        if not line.strip():
            list_indent = None
            out.append(line)
            continue
        if code_indent is not None:
            if indent >= code_indent:
                out.append(line)
                continue
            code_indent = None
        after_blank = len(out) >= 2 and not out[-1].strip() and out[-2].strip()  # noqa: PLR2004 -- blank, then text
        if after_blank and indent > _indent(out[-2]):
            # An indented block under a paragraph: reST's own literal block, a
            # napoleon section's body, or a Markdown code block.
            paragraph = out[-2].rstrip()
            if paragraph.endswith("::"):
                code_indent = indent
            elif indent >= _indent(out[-2]) + CODE_BLOCK_INDENT and not SECTION.match(paragraph):
                out[-1:] = ["", "::", ""]
                code_indent = indent
            if code_indent is not None:
                out.append(line)
                continue
        if LIST_ITEM.match(line):
            if list_indent is None and out and out[-1].strip():
                out.append("")
            list_indent = indent
        elif list_indent is not None and indent <= list_indent:
            out.append("")
            list_indent = None
        out.append(_inline(line))
    return out


def _process_docstring(
    _app: Sphinx,
    _what: str,
    _name: str,
    _obj: object,
    _options: object,
    lines: list[str],
) -> None:
    lines[:] = markdown_docstring(lines)


class _AliasView:
    """A `type` alias whose value names what exists only for a type checker.

    Sphinx 9.1 reads `__value__`, which raises NameError for such an alias. Its
    value here is the source text instead. nixidae/sphinx#1 is the same fix for
    Sphinx itself; this patch goes once a Sphinx release has it.
    """

    def __init__(self, alias: typing.TypeAliasType) -> None:
        self._alias = alias
        self.__value__ = annotationlib.call_evaluate_function(alias.evaluate_value, annotationlib.Format.STRING)
        self.__module__ = alias.__module__
        self.__name__ = alias.__name__

    def __getattr__(self, name: str) -> object:
        return getattr(self._alias, name)


def _evaluates(alias: typing.TypeAliasType) -> bool:
    try:
        alias.__value__  # noqa: B018 -- the evaluation is the test
    except NameError:
        return False
    return True


def _patch_type_aliases() -> None:
    original: Callable[..., object] = _loader._make_props_from_imported_object  # noqa: SLF001 -- the patch target

    # The keywords are Sphinx's own, passed through unchanged.
    def patched(im: _loader._ImportedObject, **kwargs: object) -> object:  # noqa: SLF001
        if kwargs.get("objtype") == "type" and isinstance(im.obj, typing.TypeAliasType) and not _evaluates(im.obj):
            im.obj = _AliasView(im.obj)
        return original(im, **kwargs)

    _loader._make_props_from_imported_object = patched  # noqa: SLF001


def _napoleon_except_inline_types(
    app: Sphinx,
    what: str,
    name: str,
    obj: object,
    options: object,
    lines: list[str],
) -> None:
    if what not in NO_INLINE_TYPE:
        napoleon._process_docstring(app, what, name, obj, options, lines)  # noqa: SLF001 -- napoleon's own handler


def _replace_napoleon(app: Sphinx) -> None:
    """Run napoleon's docstring handler for every object but those in `NO_INLINE_TYPE`."""
    for listener in list(app.events.listeners["autodoc-process-docstring"]):
        if listener.handler is napoleon._process_docstring:  # noqa: SLF001 -- napoleon's own handler
            app.disconnect(listener.id)
            app.connect("autodoc-process-docstring", _napoleon_except_inline_types, priority=listener.priority)


def _skip_framework_members(
    _app: Sphinx,
    _what: str,
    name: str,
    _obj: object,
    _skip: bool,  # noqa: FBT001 -- Sphinx's own signature
    _options: object,
) -> bool | None:
    # Every pydantic model has one, and its docstring is pydantic's. None
    # leaves the choice to autodoc.
    return True if name in FRAMEWORK_MEMBERS else None


def _configure(app: Sphinx, config: Config) -> None:
    _replace_napoleon(app)
    # The Markdown code spans that `markdown_docstring` leaves alone, as in a
    # site's own reST pages: a link where Sphinx knows the name.
    config.default_role = config.default_role or "py:obj"
    # `Store`, not `pynixd.store.Store`: the page heading names the module.
    config.add_module_names = False
    config.toc_object_entries_show_parents = "hide"
    config.python_maximum_signature_line_length = config.python_maximum_signature_line_length or SIGNATURE_LENGTH
    config.autodoc_typehints_format = "short"
    # A name imported only for the type checker stays short, `ReadContext`,
    # and two modules may define one. The link goes to the first.
    config.suppress_warnings = [*config.suppress_warnings, "ref.python"]


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    _patch_type_aliases()
    # A site with no API pages, such as dinix's, may not load autodoc itself.
    app.setup_extension("sphinx.ext.autodoc")
    app.connect("config-inited", _configure)
    app.connect("autodoc-process-docstring", _process_docstring, priority=BEFORE_NAPOLEON)
    app.connect("autodoc-skip-member", _skip_framework_members)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
