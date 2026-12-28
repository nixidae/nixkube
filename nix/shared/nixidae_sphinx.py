"""The nixidae look for every docs site, and the tags link previews read.

`sphinx_shared.extensions` names this module, so a site gets it without
touching its own `conf.py`. It sets what a site leaves unset: the logo, the
brand colours, links to the page's source on GitHub, a link back to
nixidae.org, and Open Graph tags with the nixidae.org preview card. It gives
every Graphviz graph one look, and links a node that names its code to it.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import TYPE_CHECKING, Final

from docutils import nodes
from sphinx.ext.graphviz import graphviz

if TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.config import Config

HERE: Final = Path(__file__).resolve().parent
SITE: Final = "https://nixidae.org/"
REPOSITORY: Final = "https://github.com/nixidae/nixidae/"
CARD: Final = SITE + "social.png"

# A site's path on nixidae.org and its docs directory in the repository, for
# the sites that do not live at `<project>/` and `<project>/docs/`.
PATHS: Final = {
    "nixidae": ("repo/", "docs/"),
    "pynix-review": ("pynix-review/", "pynix/pynix-review/docs/"),
}

COPYRIGHT: Final = "the nixidae authors"

SIDEBARS: Final = [
    "sidebar/nixidae.html",
    "sidebar/nixidae-brand.html",
    "sidebar/search.html",
    "sidebar/scroll-start.html",
    "sidebar/navigation.html",
    "sidebar/scroll-end.html",
]

BRAND: Final = {
    "light_css_variables": {
        "color-brand-primary": "#306998",
        "color-brand-content": "#2b6095",
        "color-brand-visited": "#5b4a9a",
    },
    "dark_css_variables": {
        "color-brand-primary": "#7eb6e1",
        "color-brand-content": "#7eb6e1",
        "color-brand-visited": "#b7a6e8",
    },
}

# GitHub's mark, from Primer's octicons, as furo's documentation gives it.
GITHUB_ICON: Final = '<svg stroke="currentColor" fill="currentColor" stroke-width="0" viewBox="0 0 16 16"><path fill-rule="evenodd" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8z"></path></svg>'

# A graph has a white ground in both themes, so its text stays black on white.
# `size` is in inches: Graphviz scales a wider graph down to the text column.
DOT_ARGS: Final = [
    "-Gsize=7.3,100",
    "-Gbgcolor=white",
    "-Gfontname=sans-serif",
    "-Nfontname=sans-serif",
    "-Efontname=sans-serif",
    "-Gfontsize=11",
    "-Nfontsize=11",
    "-Efontsize=10",
]
# The attributes of a node that name its code. nix/doc-graphs.py checks them.
CODE: Final = re.compile(r'\bfile\s*=\s*"([^"]+)"(?:\s*,\s*symbol\s*=\s*"([^"]+)")?')

DESCRIPTION_LENGTH: Final = 200
# Where a site's API reference pages go: autosummary writes them at build time.
API_PAGES: Final = "api/"


def _configure(app: Sphinx, config: Config) -> None:
    project = config.project
    url_path, source = PATHS.get(project, (f"{project}/", f"{project}/docs/"))
    static = str(HERE / "sphinx-static")

    config.html_title = project
    config.html_baseurl = config.html_baseurl or SITE + url_path
    config.html_logo = config.html_logo or str(HERE / "sphinx-static" / "nixidae.svg")
    config.html_favicon = config.html_favicon or config.html_logo
    config.html_static_path = [*config.html_static_path, static]
    config.templates_path = [*config.templates_path, str(HERE / "sphinx-templates")]
    config.html_sidebars = config.html_sidebars or {"**": SIDEBARS}
    config.html_theme_options = {
        **BRAND,
        "source_repository": REPOSITORY,
        "source_branch": "main",
        "source_directory": source,
        "footer_icons": [{"name": "GitHub", "url": REPOSITORY, "html": GITHUB_ICON, "class": ""}],
        **config.html_theme_options,
    }
    config.graphviz_output_format = "svg"
    config.graphviz_dot_args = config.graphviz_dot_args or DOT_ARGS
    # No year: a Nix build sets SOURCE_DATE_EPOCH to 1980, and Sphinx would
    # write 1980.
    config.copyright = COPYRIGHT


def _link_code(app: Sphinx, doctree: nodes.document) -> None:
    """Make each graph node that names its code a link to that file on GitHub."""
    _, docs = PATHS.get(app.config.project, ("", f"{app.config.project}/docs/"))
    source = docs.removesuffix("docs/")

    def link(match: re.Match[str]) -> str:
        file, symbol = match.groups()
        tooltip = f"{file}: {symbol}" if symbol else file
        return f'{match[0]}, URL="{REPOSITORY}blob/main/{source}{file}", target="_blank", tooltip="{tooltip}"'

    for graph in doctree.findall(graphviz):
        graph["code"] = CODE.sub(link, graph["code"])


def _first_paragraph(doctree: nodes.document) -> str:
    for paragraph in doctree.findall(nodes.paragraph):
        # Prose under a heading, not a note, a list item or a table cell.
        if not isinstance(paragraph.parent, nodes.section):
            continue
        text = " ".join(paragraph.astext().split())
        if len(text) >= 20:
            if len(text) <= DESCRIPTION_LENGTH:
                return text
            return text[:DESCRIPTION_LENGTH].rsplit(" ", 1)[0] + "…"
    return ""


def _page_context(
    app: Sphinx,
    pagename: str,
    templatename: str,
    context: dict[str, object],  # Sphinx's template context: values of every type.
    doctree: nodes.document | None,
) -> None:
    project = app.config.project
    title = html.unescape(re.sub(r"<[^>]+>", "", str(context.get("title") or project)))
    full_title = f"{project} docs · nixidae" if title == project else f"{title} · {project}"
    description = _first_paragraph(doctree) if doctree is not None else ""
    url = app.config.html_baseurl + app.builder.get_target_uri(pagename)

    tags = {
        "og:type": "website",
        "og:site_name": "nixidae",
        "og:title": full_title,
        "og:url": url,
        "og:image": CARD,
        "og:image:width": "1200",
        "og:image:height": "630",
        "og:image:alt": "The nixidae mark beside the words: Python speaks Nix.",
    }
    lines = [f'<meta property="{key}" content="{html.escape(value)}">' for key, value in tags.items()]
    lines.append('<meta name="twitter:card" content="summary_large_image">')
    if description:
        lines.append(f'<meta property="og:description" content="{html.escape(description)}">')
        lines.append(f'<meta name="description" content="{html.escape(description)}">')
    context["metatags"] = f"{context.get('metatags', '')}\n" + "\n".join(lines)

    # A page built from another file links to that file. A page the build
    # writes has no file to edit, so it keeps only the view of its source.
    if source := app.config.nixidae_sources.get(pagename):
        context["theme_source_edit_link"] = f"{REPOSITORY}edit/main/{source}"
        context["theme_source_view_link"] = f"{REPOSITORY}blob/main/{source}"
    elif pagename.startswith(API_PAGES):
        # autodoc links each object to its source, and the page has no file.
        context["theme_top_of_page_buttons"] = []
    elif pagename in app.config.nixidae_generated:
        context["theme_top_of_page_buttons"] = ["view"]
        context["theme_source_repository"] = ""


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    # Pages the build writes, by docname. sphinx-site.nix sets it from `pages`.
    app.add_config_value("nixidae_generated", [], "html", list)
    # Pages copied from elsewhere in the repository: docname to repository path.
    app.add_config_value("nixidae_sources", {}, "html", dict)
    # After Sphinx's own copyright-year correction, which runs at priority 800
    # and would put a year back.
    app.connect("config-inited", _configure, priority=900)
    app.connect("html-page-context", _page_context)
    app.connect("doctree-read", _link_code)
    app.setup_extension("sphinx.ext.graphviz")
    app.setup_extension("nixidae_options")
    app.setup_extension("nixidae_api")
    app.setup_extension("nixidae_reference")
    app.setup_extension("nixidae_recording")
    app.setup_extension("nixidae_sidebar")
    app.add_css_file("nixidae.css")
    app.add_js_file("nixidae.js")
    return {"parallel_read_safe": True, "parallel_write_safe": True}
