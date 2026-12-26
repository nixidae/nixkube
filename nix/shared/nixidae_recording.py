"""A terminal recording that a page plays. nixidae/nixidae#1977.

``recording`` shows an asciicast in asciinema's player. The text under it says
what happens, for a reader who does not play it::

    ```{recording} ../recordings/build.cast
    :poster: 12

    Four builds appear as a tree.
    ```

``:poster:`` is the second whose screen shows before the reader starts it.

sphinx-site.nix fetches the player for a site with ``recordings = true``. The
site serves it, and only a page with a recording loads it.
"""

from __future__ import annotations

import html
import os
from typing import TYPE_CHECKING, ClassVar, Final

from docutils import nodes
from docutils.parsers.rst import directives
from sphinx.util.docutils import SphinxDirective

if TYPE_CHECKING:
    from docutils.nodes import Node
    from sphinx.application import Sphinx
    from sphinx.config import Config
    from sphinx.writers.html5 import HTML5Translator

#: A directory that holds ``asciinema-player/``, or nothing.
PLAYER: Final = os.environ.get("NIXIDAE_ASCIINEMA_PLAYER")


class recording(nodes.General, nodes.Element):  # noqa: N801 -- docutils names a node in lower case
    """The player. Its children are the text under it."""


class RecordingDirective(SphinxDirective):
    """``recording``: plays an asciicast."""

    required_arguments = 1
    has_content = True
    option_spec: ClassVar = {"poster": directives.nonnegative_int}

    def run(self) -> list[Node]:
        if PLAYER is None:
            raise self.error("recording: this site has no player. Set `recordings = true` in its nix/docs.nix.")
        self.assert_has_content()
        source, path = self.env.relfn2path(self.arguments[0])
        self.env.note_dependency(source)
        if not os.path.isfile(path):  # noqa: PTH113 -- Sphinx gives a string
            raise self.error(f"recording: {source} does not exist")
        # Sphinx copies each of these files to the site's `_downloads/`.
        file = str(self.env.dlfiles.add_file(self.env.docname, source))
        node = recording("", *self.parse_content_to_nodes(), file=file, poster=self.options.get("poster", 0))
        self.set_source_info(node)
        return [node]


def _visit(self: HTML5Translator, node: recording) -> None:
    cast = f"{self.builder.dlpath}/{node['file']}"
    self.body.append(
        '<figure class="nixidae-recording">'
        f'<div data-cast="{html.escape(cast)}" data-poster="npt:{node["poster"]}"></div>'
        "<figcaption>"
    )


def _depart(self: HTML5Translator, node: recording) -> None:
    del node
    self.body.append("</figcaption></figure>")


def _configure(app: Sphinx, config: Config) -> None:
    del app
    if PLAYER is not None:
        config.html_static_path = [*config.html_static_path, PLAYER]


def _page_context(
    app: Sphinx,
    pagename: str,
    templatename: str,
    context: dict[str, object],  # Sphinx's template context: values of every type.
    doctree: nodes.document | None,
) -> None:
    del pagename, templatename, context
    if doctree is not None and next(doctree.findall(recording), None) is not None:
        app.add_css_file("asciinema-player/asciinema-player.css")
        app.add_js_file("asciinema-player/asciinema-player.min.js")


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    app.add_node(recording, html=(_visit, _depart))
    app.add_directive("recording", RecordingDirective)
    app.connect("config-inited", _configure)
    app.connect("html-page-context", _page_context)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
