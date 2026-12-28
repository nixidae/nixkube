"""How every docs site shows a Python API: autodoc and autosummary settings.

The docstrings in nixidae are reStructuredText, as ``docs/docstrings.md`` says,
so autodoc and napoleon read them as they are.
"""

from __future__ import annotations

import re
import typing
from typing import TYPE_CHECKING, Final

import annotationlib
from sphinx.ext import napoleon
from sphinx.ext.autodoc._dynamic import _loader

from nixidae_names import IndexedPythonDomain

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

# Before napoleon, at the default 500, so it never reads the signature as text.
SIGNATURE_LINE_FIRST: Final = 400


class _AliasView:
    """A ``type`` alias whose value names what exists only for a type checker.

    Sphinx 9.1 reads ``__value__``, which raises :exc:`NameError` for such an alias. Its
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
    def patched(im: _loader._ImportedObject, **kwargs: object) -> object:  # noqa: SLF001 -- its argument
        if kwargs.get("objtype") == "type" and isinstance(im.obj, typing.TypeAliasType) and not _evaluates(im.obj):
            im.obj = _AliasView(im.obj)
        return original(im, **kwargs)

    _loader._make_props_from_imported_object = patched  # noqa: SLF001 -- the patch target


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
    """Run napoleon's docstring handler for every object but those in :data:`NO_INLINE_TYPE`."""
    for listener in list(app.events.listeners["autodoc-process-docstring"]):
        if listener.handler is napoleon._process_docstring:  # noqa: SLF001 -- napoleon's own handler
            app.disconnect(listener.id)
            app.connect("autodoc-process-docstring", _napoleon_except_inline_types, priority=listener.priority)


def _drop_signature_line(
    _app: Sphinx,
    _what: str,
    name: str,
    _obj: object,
    _options: object,
    lines: list[str],
) -> None:
    # nanobind starts every docstring with the signature, ``f(x: int) -> int``.
    # autodoc takes it off the page body, but autosummary shows it as the summary.
    short = name.rpartition(".")[2]
    if lines and re.fullmatch(rf"{re.escape(short)}\(.*\)(\s*->.*)?", lines[0].strip()):
        del lines[0]
        while lines and not lines[0].strip():
            del lines[0]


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
    # A single-backtick span, as in a site's own reST pages: a link where
    # Sphinx knows the name.
    config.default_role = config.default_role or "py:obj"
    # `Store`, not `pynixd.store.Store`: the page heading names the module.
    config.add_module_names = False
    config.toc_object_entries_show_parents = "hide"
    config.python_maximum_signature_line_length = config.python_maximum_signature_line_length or SIGNATURE_LENGTH
    config.autodoc_typehints_format = "short"
    # A name imported only for the type checker stays short, `ReadContext`,
    # and two modules may define one. The link goes to the first.
    config.suppress_warnings = [*config.suppress_warnings, "ref.python"]


def _link_sources_to_index(app: Sphinx) -> list[object]:
    """Make each source page's ``[docs]`` link land on the object's index entry.

    viewcode links to the last page that documents the object, and a
    ``:no-index:`` page has no anchor for it. Its list of modules also names
    each module with no source to show, such as an extension.
    """
    modules = getattr(app.env, "_viewcode_modules", {})
    objects = app.env.domains.python_domain.objects
    for module, entry in list(modules.items()):
        if not entry:
            del modules[module]
            continue
        _code, _tags, used, reference = entry
        for name in list(used):
            if found := objects.get(f"{reference}.{name}"):
                used[name] = found.docname
            else:
                del used[name]
    return []


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    _patch_type_aliases()
    app.add_domain(IndexedPythonDomain, override=True)
    # A site with no API pages, such as dinix's, may not load autodoc itself.
    app.setup_extension("sphinx.ext.autodoc")
    app.connect("config-inited", _configure)
    app.connect("autodoc-process-docstring", _drop_signature_line, priority=SIGNATURE_LINE_FIRST)
    app.connect("autodoc-skip-member", _skip_framework_members)
    # Before viewcode, at the default 500, writes the source pages.
    app.connect("html-collect-pages", _link_sources_to_index, priority=400)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
