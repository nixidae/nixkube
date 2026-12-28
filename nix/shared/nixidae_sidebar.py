"""The navigation tree of the sidebar, worked out once for a site and not once for each page.

furo asks Sphinx for the whole tree on every page. On pynixd's site, with 545
entries on 1005 pages, that was 430 of 566 seconds of processor time. Two things
differ between pages: the links are relative to the page, and the entries on the
way to the page are marked as current. This module keeps the tree as text with
gaps for those two, and fills them for each page. The HTML is the one that furo
writes.

nixidae_sphinx sets this extension up, so a site needs no conf.py change.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from bs4 import BeautifulSoup, Tag
from furo.navigation import get_navigation_tree
from sphinx.builders.html import StandaloneHTMLBuilder
from sphinx.environment.adapters.toctree import global_toctree_for_doc
from sphinx.errors import ExtensionError
from sphinx.util.osutil import relative_uri

if TYPE_CHECKING:
    from docutils import nodes
    from sphinx.application import Sphinx

# A private-use character, so no title holds it. The number between two of them names a gap.
MARK: Final = "\ue000"
GAP: Final = re.compile(rf' (?:class|checked)="{MARK}(\d+){MARK}"|{MARK}(\d+){MARK}')
# A page at the root of the site that no tree names: its links are relative to the root, and nothing is current.
NO_PAGE: Final = ""


@dataclass(frozen=True, slots=True)
class Marked:
    """A gap whose text says if *node* is on the way to the page."""

    node: int
    plain: str
    current: str
    # The entry of the page itself. An entry that only leads to it has the text `current`.
    last: str


@dataclass(frozen=True, slots=True)
class Link:
    """A gap for a link to the page at *target*, which is relative to the root of the site."""

    target: str


def _class(names: list[str]) -> str:
    return f' class="{html.escape(" ".join(names))}"' if names else ""


def _marked(element: Tag, node: int) -> Marked:
    if element.name == "input":
        return Marked(node, "", ' checked=""', ' checked=""')
    names = [str(name) for name in element.get_attribute_list("class") if name]
    if element.name == "a":
        current = ["current", *names]
    elif "has-children" in names:
        # furo adds its class after Sphinx has marked the entry.
        current = [*(name for name in names if name != "has-children"), "current", "has-children"]
    else:
        current = [*names, "current"]
    last = [*current, "current-page"] if element.name == "li" else current
    return Marked(node, _class(names), _class(current), _class(last))


class Sidebar:
    """The tree of one site. :meth:`at` gives it as one page shows it."""

    def __init__(self, tree: str) -> None:
        soup = BeautifulSoup(tree, "html.parser")
        gaps: list[Marked | Link] = []
        # The nodes that are current on a page, by the page, and its own entry.
        self._current: dict[str, set[int]] = {}
        self._last: dict[str, int] = {}
        ids = {id(element): node for node, element in enumerate(soup.find_all(["ul", "li", "a", "input"]))}

        def gap(value: Marked | Link) -> str:
            gaps.append(value)
            return f"{MARK}{len(gaps) - 1}{MARK}"

        for link in soup.find_all("a", class_="internal"):
            target = str(link["href"])
            above = [parent for parent in link.parents if id(parent) in ids]
            boxes = [box for li in above if (box := li.find("input", recursive=False)) is not None]
            self._current.setdefault(target, set()).update(ids[id(element)] for element in (link, *above, *boxes))
            self._last[target] = ids[id(next(parent for parent in above if parent.name == "li"))]
            link["href"] = gap(Link(target))
        for element in soup.find_all(["ul", "li", "a", "input"]):
            slot = gap(_marked(element, ids[id(element)]))
            element["checked" if element.name == "input" else "class"] = slot

        pieces = GAP.split(str(soup))
        # The pattern has two groups, so each gap gives a text, a number and None in one order or the other.
        self._texts = pieces[::3]
        self._gaps = [gaps[int(a or b)] for a, b in zip(pieces[1::3], pieces[2::3], strict=True)]

    def names(self, page: str) -> bool:
        """Say if the tree has an entry for *page*. The page of a source file has none."""
        return page in self._current

    def at(self, page: str) -> str:
        """Give the tree on the page at the URI *page*, relative to the root of the site."""
        current = self._current.get(page, set())
        last = self._last.get(page)
        out = [self._texts[0]]
        for slot, text in zip(self._gaps, self._texts[1:], strict=True):
            match slot:
                case Link(target):
                    out.append(html.escape(relative_uri(page, target) or "#"))
                case Marked(node) if node == last:
                    out.append(slot.last)
                case Marked(node) if node in current:
                    out.append(slot.current)
                case Marked():
                    out.append(slot.plain)
            out.append(text)
        return "".join(out)


class _Navigation:
    """Take the tree from furo's hands before its handler runs, and put the page's own in after it."""

    def __init__(self) -> None:
        self.sidebar: Sidebar | None = None
        self.checked = False
        self.toctree: object = None

    def before(
        self,
        _app: Sphinx,
        _pagename: str,
        _templatename: str,
        context: dict[str, object],  # Sphinx's template context: values of every type.
        _doctree: nodes.document | None,
    ) -> None:
        # Without `toctree` furo makes an empty tree, at no cost.
        self.toctree = context.pop("toctree", None)

    def after(
        self,
        app: Sphinx,
        pagename: str,
        _templatename: str,
        context: dict[str, object],  # As above.
        _doctree: nodes.document | None,
    ) -> None:
        if self.toctree is None or not isinstance(app.builder, StandaloneHTMLBuilder):
            return
        context["toctree"] = self.toctree
        if self.sidebar is None:
            self.sidebar = Sidebar(_furo_tree(app.builder, NO_PAGE))
        page = app.builder.get_target_uri(pagename)
        tree = self.sidebar.at(page)
        # One page of each site, or a new furo or Sphinx could write another tree and nobody would see it.
        if not self.checked and self.sidebar.names(page):
            self.checked = True
            if tree != _furo_tree(app.builder, pagename):
                message = f"the sidebar of {pagename} is not the one that furo writes: see nixidae_sidebar.py"
                raise ExtensionError(message)
        context["furo_navigation_tree"] = tree


def _furo_tree(builder: StandaloneHTMLBuilder, pagename: str) -> str:
    """Give the tree on *pagename* as furo makes it, with the arguments of its ``_compute_navigation_tree``."""
    tree = global_toctree_for_doc(
        builder.env,
        pagename,
        builder,
        tags=builder.tags,
        collapse=False,
        includehidden=True,
        maxdepth=-1,
        titles_only=True,
    )
    return get_navigation_tree(builder.render_partial(tree)["fragment"])


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    navigation = _Navigation()
    # furo's own handler has the default priority, 500.
    app.connect("html-page-context", navigation.before, priority=400)
    app.connect("html-page-context", navigation.after, priority=600)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
