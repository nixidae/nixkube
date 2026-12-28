"""Sphinx's Python domain with an index of its names, so that a link asks a few names and not all.

An unqualified name in a docstring, such as ``Store``, is a link to the object
whose full name ends in ``.Store``. Sphinx looks at every name of the site for
each such link: on pynixd's site, 32,000 links. The names that can match share
their last part with the link, so an index by the last part gives the same
objects, in the same order.

nixidae_api sets this domain up in place of Sphinx's own.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from sphinx.domains.python import PythonDomain

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet
    from typing import Any

    from sphinx.domains.python import ObjectEntry
    from sphinx.environment import BuildEnvironment


def _last(name: str) -> str:
    return name.rpartition(".")[2]


class IndexedPythonDomain(PythonDomain):
    """:class:`~sphinx.domains.python.PythonDomain` whose search asks an index."""

    _names: dict[str, list[str]] | None = None
    _asked: dict[str, ObjectEntry] | None = None

    @property
    def objects(self) -> dict[str, ObjectEntry]:
        """All objects by full name, or the ones that the search under way can match."""
        return super().objects if self._asked is None else self._asked

    def note_object(self, name: str, objtype: str, node_id: str, aliased: bool = False, location: Any = None) -> None:  # noqa: FBT001, FBT002 -- Sphinx's own signature
        """Drop the index: it lacks *name*."""
        self._names = None
        super().note_object(name, objtype, node_id, aliased, location)

    def clear_doc(self, docname: str) -> None:
        """Drop the index: it holds the names of *docname*."""
        self._names = None
        super().clear_doc(docname)

    def merge_domaindata(self, docnames: AbstractSet[str], otherdata: dict[str, Any]) -> None:
        """Drop the index: it lacks the names of the other process."""
        self._names = None
        super().merge_domaindata(docnames, otherdata)

    def find_obj(
        self,
        env: BuildEnvironment,
        modname: str,
        classname: str,
        name: str,
        type: str | None,  # noqa: A002 -- Sphinx's own signature
        searchmode: int = 0,
    ) -> list[tuple[str, ObjectEntry]]:
        """Find *name* as Sphinx does. Only the search by the end of a name, *searchmode* 1, reads all names."""
        if searchmode != 1:
            return super().find_obj(env, modname, classname, name, type, searchmode)
        everything = super().objects
        if self._names is None:
            self._names = defaultdict(list)
            for full in everything:
                self._names[_last(full)].append(full)
        last = _last(name.removesuffix("()"))
        self._asked = {full: everything[full] for full in self._names.get(last, ())}
        try:
            return super().find_obj(env, modname, classname, name, type, searchmode)
        finally:
            self._asked = None
