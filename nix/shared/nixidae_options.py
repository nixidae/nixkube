"""A Nix module tree's options as Sphinx objects, evaluated with huggorm.

nixidae/nixidae#1969. A page writes

    ```{nix-options}
    :prefixes: deployment. kubernetes.
    ```

and the build reads the options from JSON that options-json.nix evaluates
with huggorm: `{ root, repoPath, options }`, the source tree, its path in
nixidae/nixidae, and `lib.optionAttrSetToDocList` of the tree's options.
`NIXIDAE_OPTIONS_JSON` maps a source name to that file, and `:source:` picks
one, `default` unless given. Each
option becomes a `nix:option` object: an index entry, a page table of
contents entry, and a target for `{nix:option}` and `{option}`. Its
description is MyST, and its type, default, example and declarations are
fields built as nodes.

nixidae_sphinx sets this extension up, so a site needs no conf.py change.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Final

from docutils import nodes
from docutils.parsers.rst import directives
from sphinx import addnodes
from sphinx.directives import ObjectDescription
from sphinx.domains import Domain, ObjType
from sphinx.roles import XRefRole
from sphinx.util.docutils import SphinxDirective
from sphinx.util.nodes import make_id, make_refnode

if TYPE_CHECKING:
    from collections.abc import Iterator

    from docutils.nodes import Element, Node
    from docutils.parsers.rst.states import Inliner
    from sphinx.addnodes import desc_signature, pending_xref
    from sphinx.application import Sphinx
    from sphinx.builders import Builder
    from sphinx.environment import BuildEnvironment

REPOSITORY: Final = "https://github.com/nixidae/nixidae/blob/main/"
JSON_VARIABLE: Final = "NIXIDAE_OPTIONS_JSON"
# The longest colon fence a description could hold is far shorter.
FENCE: Final = ":" * 12


@dataclass(frozen=True, slots=True)
class Declaration:
    label: str
    url: str | None


@dataclass(frozen=True, slots=True)
class Value:
    """A default or an example: Nix code, or prose from ``lib.literalMD``."""

    text: str
    markdown: bool = False


@dataclass(frozen=True, slots=True)
class NixOption:
    name: str
    type: str
    description: str
    default: Value | None
    example: Value | None
    declarations: tuple[Declaration, ...]
    read_only: bool
    visible: bool
    internal: bool


def _value(value: object) -> Value | None:
    """A default or example. The module system renders most as Nix text already."""
    if value is None:
        return None
    if isinstance(value, dict) and value.get("_type") in {"literalExpression", "literalMD"}:
        return Value(str(value["text"]), markdown=value["_type"] == "literalMD")
    return Value(json.dumps(value))


def _declaration(path: str, root: str, repo_path: str) -> Declaration:
    prefix = root.rstrip("/") + "/"
    if path.startswith(prefix):
        relative = path.removeprefix(prefix)
        return Declaration(relative, f"{REPOSITORY}{repo_path}/{relative}")
    return Declaration(path, None)


def parse(document: dict[str, object]) -> list[NixOption]:  # The JSON the Nix file returns.
    """The options in a `{ root, repoPath, options }` document. Pure."""
    root = str(document["root"])
    repo_path = str(document["repoPath"])
    raw = document["options"]
    if not isinstance(raw, list):
        raise TypeError("options must be a list, as lib.optionAttrSetToDocList returns")
    return [
        NixOption(
            name=entry["name"],
            type=entry.get("type", ""),
            description=entry.get("description") or "",
            default=_value(entry.get("default")),
            example=_value(entry.get("example")),
            declarations=tuple(_declaration(str(d), root, repo_path) for d in entry.get("declarations", [])),
            read_only=bool(entry.get("readOnly")),
            visible=entry.get("visible", True) is True,
            internal=bool(entry.get("internal")),
        )
        for entry in raw
    ]


def _sources() -> dict[str, str]:
    raw = os.environ.get(JSON_VARIABLE)
    return json.loads(raw) if raw else {}


@cache
def load(json_file: str) -> tuple[NixOption, ...]:
    with Path(json_file).open() as file:
        return tuple(parse(json.load(file)))


class NixOptionDirective(ObjectDescription[str]):
    """One option. `nix-options` writes these; a page can too."""

    has_content = True
    required_arguments = 1
    final_argument_whitespace = False

    # The option behind each name, filled by `nix-options` before it parses.
    known: ClassVar[dict[str, NixOption]] = {}

    def run(self) -> list[Node]:
        result = super().run()
        option = self.known.get(self.arguments[0])
        if option is not None and _hidden(option):
            for node in result:
                if isinstance(node, addnodes.desc):
                    node["classes"].append("nix-internal")
        return result

    def handle_signature(self, sig: str, signode: desc_signature) -> str:
        signode["fullname"] = sig
        signode += addnodes.desc_name(sig, sig)
        option = self.known.get(sig)
        if option is not None and _hidden(option):
            label = "internal" if option.internal else "hidden"
            signode += nodes.inline(label, label, classes=["nix-option-badge"])
        return sig

    def add_target_and_index(self, name: str, sig: str, signode: desc_signature) -> None:
        node_id = make_id(self.env, self.state.document, "nix-option", name)
        signode["ids"].append(node_id)
        self.state.document.note_explicit_target(signode)
        domain = self.env.get_domain("nix")
        if isinstance(domain, NixDomain):
            domain.note_option(name, self.env.docname, node_id)
        self.indexnode["entries"].append(("single", f"{name} (Nix option)", node_id, "", None))

    def _object_hierarchy_parts(self, sig_node: desc_signature) -> tuple[str, ...]:
        return (sig_node["fullname"],)

    def _toc_entry_name(self, sig_node: desc_signature) -> str:
        return sig_node["fullname"]

    def transform_content(self, content_node: addnodes.desc_content) -> None:
        option = self.known.get(self.arguments[0])
        if option is not None:
            content_node += self._fields(option)

    def _shown(self, value: Value) -> list[Node]:
        return self.parse_text_to_nodes(value.text) if value.markdown else [_code(value.text)]

    def _fields(self, option: NixOption) -> nodes.field_list:
        fields = nodes.field_list(classes=["nix-option-fields"])
        kind = nodes.paragraph(text=option.type + (" (read only)" if option.read_only else ""))
        fields += _field("Type", kind)
        if option.default is not None:
            fields += _field("Default", *self._shown(option.default))
        if option.example is not None:
            fields += _field("Example", *self._shown(option.example))
        if option.declarations:
            where = nodes.paragraph()
            for index, declaration in enumerate(option.declarations):
                if index:
                    where += nodes.Text(", ")
                if declaration.url:
                    where += nodes.reference(declaration.label, declaration.label, refuri=declaration.url)
                else:
                    where += nodes.literal(declaration.label, declaration.label)
            fields += _field("Declared in", where)
        return fields


def _hidden(option: NixOption) -> bool:
    """Internal, or declared `visible = false`: shown only on request."""
    return option.internal or not option.visible


def _field(label: str, *body: Node) -> nodes.field:
    field = nodes.field()
    field += nodes.field_name(label, label)
    field_body = nodes.field_body()
    field_body.extend(body)
    field += field_body
    return field


def _code(value: str) -> Node:
    if "\n" in value:
        block = nodes.literal_block(value, value)
        block["language"] = "nix"
        return block
    paragraph = nodes.paragraph()
    paragraph += nodes.literal(value, value)
    return paragraph


class NixOptionsDirective(SphinxDirective):
    """Every option whose name starts with one of `prefixes`, or every option without them."""

    has_content = False
    option_spec: ClassVar[dict[str, object]] = {
        "prefixes": directives.unchanged,
        "source": directives.unchanged,
    }

    def run(self) -> list[Node]:
        name = self.options.get("source", "default")
        source = _sources().get(name)
        if source is None:
            raise self.error(f"{JSON_VARIABLE} names no options source {name!r}")
        prefixes = tuple(self.options.get("prefixes", "").split())
        chosen = [option for option in load(source) if not prefixes or option.name.startswith(prefixes)]
        NixOptionDirective.known.update((option.name, option) for option in chosen)
        text = "\n".join(f"{FENCE}{{nix:option}} {option.name}\n{option.description}\n{FENCE}\n" for option in chosen)
        hidden = sum(1 for option in chosen if _hidden(option))
        # nixidae.js turns this into the button that shows the hidden options.
        # Without JavaScript nothing is hidden, and the line says why.
        toggle = nodes.container(classes=["nix-internal-toggle"])
        toggle += nodes.paragraph(text=f"{hidden} options are internal or hidden, and marked so.")
        return [toggle, *self.parse_text_to_nodes(text)] if hidden else self.parse_text_to_nodes(text)


class NixDomain(Domain):
    name = "nix"
    label = "Nix"
    object_types: ClassVar[dict[str, ObjType]] = {"option": ObjType("option", "option")}
    directives: ClassVar[dict[str, type]] = {"option": NixOptionDirective}
    roles: ClassVar[dict[str, XRefRole]] = {"option": XRefRole()}
    initial_data: ClassVar[dict[str, dict[str, tuple[str, str]]]] = {"options": {}}

    @property
    def options(self) -> dict[str, tuple[str, str]]:
        return self.data.setdefault("options", {})

    def note_option(self, name: str, docname: str, node_id: str) -> None:
        self.options[name] = (docname, node_id)

    def clear_doc(self, docname: str) -> None:
        for name, (doc, _) in list(self.options.items()):
            if doc == docname:
                del self.options[name]

    def merge_domaindata(self, docnames: set[str], otherdata: dict[str, object]) -> None:
        theirs = otherdata.get("options", {})
        if isinstance(theirs, dict):
            for name, (doc, node_id) in theirs.items():
                if doc in docnames:
                    self.options[name] = (doc, node_id)

    def resolve_xref(
        self,
        env: BuildEnvironment,
        fromdocname: str,
        builder: Builder,
        typ: str,
        target: str,
        node: pending_xref,
        contnode: Element,
    ) -> Element | None:
        entry = self.options.get(target)
        if entry is None:
            return None
        return make_refnode(builder, fromdocname, entry[0], entry[1], contnode, target)

    def resolve_any_xref(
        self,
        env: BuildEnvironment,
        fromdocname: str,
        builder: Builder,
        target: str,
        node: pending_xref,
        contnode: Element,
    ) -> list[tuple[str, Element]]:
        found = self.resolve_xref(env, fromdocname, builder, "option", target, node, contnode)
        return [("nix:option", found)] if found is not None else []

    def get_objects(self) -> Iterator[tuple[str, str, str, str, str, int]]:
        for name, (docname, node_id) in self.options.items():
            yield name, name, "option", docname, node_id, 1


def _option_role(
    name: str,
    rawtext: str,
    text: str,
    lineno: int,
    inliner: Inliner,
    options: dict[str, object] | None = None,  # docutils' role signature.
    content: list[str] | None = None,
) -> tuple[list[Node], list[nodes.system_message]]:
    """`{option}` from the NixOS manual: a link when this site documents it."""
    xref = addnodes.pending_xref(rawtext, refdomain="nix", reftype="option", reftarget=text, refexplicit=False)
    xref += nodes.literal(rawtext, text, classes=["xref", "nix", "nix-option"])
    return [xref], []


def _literal_role(
    name: str,
    rawtext: str,
    text: str,
    lineno: int,
    inliner: Inliner,
    options: dict[str, object] | None = None,  # docutils' role signature.
    content: list[str] | None = None,
) -> tuple[list[Node], list[nodes.system_message]]:
    """`{var}` and `{env}` from the NixOS manual: code, nothing more."""
    return [nodes.literal(rawtext, text)], []


def setup(app: Sphinx) -> dict[str, object]:  # The metadata Sphinx reads: bools and strings.
    app.add_domain(NixDomain)
    app.add_directive("nix-options", NixOptionsDirective)
    # The NixOS manual's roles. Sphinx has `command`, `file` and `manpage`.
    # Sphinx looks a role up in the standard domain before the generic roles,
    # and the standard domain's `option` is a program's command-line option.
    app.add_role_to_domain("std", "option", _option_role, override=True)
    app.add_role("option", _option_role, override=True)
    app.add_role("var", _literal_role)
    app.add_role("env", _literal_role)
    return {"parallel_read_safe": False, "parallel_write_safe": True}
