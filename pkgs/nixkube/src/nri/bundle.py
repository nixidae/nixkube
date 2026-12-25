# SPDX-License-Identifier: Apache-2.0
"""NixKubeBundle: a resource that names store paths for each system, and placeholders in a pod spec that NRI
replaces with the node's own (RFC-009 Proposal 6, a prototype).

A pod names its resource with `PATHS_ANNOTATION`: one name for every container, or a JSON map from container name to
resource name, which leaves out a container it does not name. Its command, args and env values carry `nixkube.nixidae.org/KEY`
where a store path goes. The kubelet expands `$(VAR)` before NRI sees the container, so a placeholder in an env
value reaches the args as text, and is replaced there too. The key `result` is linked at `/nix/var/result`.

A pod may instead name its resource through a container's `image`: `localhost:<port>/nkb/<namespace>/<name>`, which
nixkube's registry on the node serves as an empty image (`registry.py`, nixidae/nixidae#1878).

`spec.init.<system>` holds the system's root init (`rootinit.py`, RFC-009 Proposal 7). It is a map of its own, not a
key beside the paths: a CRD schema cannot give one key of a map a type of its own.
"""

import contextlib
import dataclasses
import json
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ..store import STORE_PATH_RE
from .rootinit import Init, InitRefused, parse_init

GROUP: Final = "nixkube.nixidae.org"
VERSION: Final = f"{GROUP}/v1alpha1"
KIND: Final = "NixKubeBundle"
PLURAL: Final = "nixkubebundles"
PATHS_ANNOTATION: Final = f"{GROUP}/paths"
KEY_ATTRIBUTE: Final = "bundleKey"
"""A CSI volume attribute: the key of the pod's NixKubeBundle whose store path is the volume's package. The pod
names its resource once, with `PATHS_ANNOTATION`, for NRI, CSI and the controller alike."""
RESULT_KEY: Final = "result"
REGISTRY_REPOSITORY: Final = "nkb"
"""The first path segment of an image that names a NixKubeBundle. Another segment can serve other images."""
REGISTRY_REPOSITORIES: Final = frozenset({REGISTRY_REPOSITORY, "storepaths"})
"""Every first segment that names one: `storepaths` is the name before the kind was NixKubeBundle
(nixidae/nixidae#1883). A running pod keeps the image name it started with, and its next container start reads it."""
REGISTRY_HOST: Final = "localhost"
"""The only host the registry answers to. The node's /etc/hosts maps it to whichever loopback the node has."""
NAME_RE: Final = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")

PLACEHOLDER_RE: Final = re.compile(re.escape(GROUP) + r"/([A-Za-z_][A-Za-z0-9_]*)")
# A value is a store path or a path inside one: `lib.getExe` gives `/nix/store/...-hello/bin/hello`.
_VALUE_RE: Final = re.compile(STORE_PATH_RE.pattern + r"(/[^\x00]*)?")


class PathsRefused(ValueError):
    """The resource or a placeholder cannot give this container a store path. The message reaches the pod."""


@dataclasses.dataclass(frozen=True, slots=True)
class Values:
    """One system's entries of a NixKubeBundle."""

    name: str
    system: str
    paths: Mapping[str, str]
    init: Init | None = None

    @property
    def result(self) -> Path | None:
        value = self.paths.get(RESULT_KEY)
        return None if value is None else Path(value)

    def store_paths(self) -> set[Path]:
        """The store path of every entry: a key the container does not name is still in the resource's closure."""
        return {Path(match.group()) for value in self.paths.values() if (match := STORE_PATH_RE.match(value))}


def parse_values(resource: Mapping[str, Any], system: str) -> Values:  # Any: the resource is JSON from the API
    """The entries of *resource* for *system*. A resource with no entry for the node's system is refused: the pod
    would start without its programs."""
    name = str(resource.get("metadata", {}).get("name", "?"))
    spec = resource.get("spec")
    if not isinstance(spec, Mapping):
        raise PathsRefused(f"{KIND} {name} has no spec")
    systems = spec.get("systems")
    if not isinstance(systems, Mapping):
        raise PathsRefused(f"{KIND} {name} has no systems")
    paths = systems.get(system)
    if not isinstance(paths, Mapping):
        raise PathsRefused(f"{KIND} {name} has no entry for {system}, only for {', '.join(sorted(systems))}")
    for key, value in paths.items():
        if not isinstance(value, str) or not _VALUE_RE.fullmatch(value):
            raise PathsRefused(f"{KIND} {name}: {key!r} for {system} is {value!r}, not a path in the store")
    init = None
    if (raw_init := (spec.get("init") or {}).get(system)) is not None:
        try:
            init = parse_init(raw_init, f"{KIND} {name} init.{system}")
        except InitRefused as error:
            raise PathsRefused(str(error)) from error
    return Values(name=name, system=system, paths=dict(paths), init=init)


def parse_annotation(value: str) -> str | dict[str, str]:
    """`PATHS_ANNOTATION`: one resource name, or a JSON map from container name to resource name."""
    if not value.lstrip().startswith("{"):
        return value
    try:
        parsed = json.loads(value)
    except ValueError as error:
        raise PathsRefused(f"{PATHS_ANNOTATION} is not JSON: {error}") from error
    if not isinstance(parsed, dict) or not all(isinstance(v, str) for v in parsed.values()):
        raise PathsRefused(f"{PATHS_ANNOTATION} is not a map from container name to {KIND} name")
    return parsed


def resource_for(value: str, container: str) -> str | None:
    """The resource *container* takes, or None when the annotation is a map that leaves it out."""
    parsed = parse_annotation(value)
    return parsed if isinstance(parsed, str) else parsed.get(container)


def resource_names(value: str) -> tuple[str, ...]:
    """Every resource the annotation names."""
    parsed = parse_annotation(value)
    return (parsed,) if isinstance(parsed, str) else tuple(sorted(set(parsed.values())))


def image_resource(image: str, port: int) -> tuple[str, str] | None:
    """The namespace and name of the NixKubeBundle *image* names on nixkube's registry at *port*, or None
    when *image* is on another registry. The tag and digest are ignored: every name is the same image."""
    host, sep, rest = image.partition("/")
    if not sep or host != f"{REGISTRY_HOST}:{port}":
        return None
    segments = rest.partition("@")[0].split("/")
    segments[-1] = segments[-1].partition(":")[0]
    match segments:
        case [repository, namespace, name] if (
            repository in REGISTRY_REPOSITORIES and NAME_RE.fullmatch(namespace) and NAME_RE.fullmatch(name)
        ):
            return namespace, name
    raise PathsRefused(
        f"{image} is on nixkube's registry and names no {KIND}: use {host}/{REGISTRY_REPOSITORY}/<namespace>/<name>"
    )


def container_resource(annotation: str | None, container: str, image: str, namespace: str, port: int) -> str | None:
    """The NixKubeBundle *container* takes, from the pod's `PATHS_ANNOTATION` value and from the container's
    *image*; None when neither names one. Refused when the image names another namespace, or when the two disagree."""
    by_annotation = None if annotation is None else resource_for(annotation, container)
    found = image_resource(image, port)
    if found is None:
        return by_annotation
    image_namespace, by_image = found
    if image_namespace != namespace:
        raise PathsRefused(f"{image} names a {KIND} in {image_namespace}, and the pod is in {namespace}")
    if by_annotation is not None and by_annotation != by_image:
        raise PathsRefused(f"{PATHS_ANNOTATION} names {KIND} {by_annotation} and {image} names {by_image}")
    return by_image


def substitute(text: str, values: Values) -> str:
    """*text* with every placeholder replaced. A placeholder the resource does not hold is refused."""

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = values.paths.get(key)
        if value is None:
            raise PathsRefused(f"{KIND} {values.name} has no {key!r} for {values.system}")
        return value

    return PLACEHOLDER_RE.sub(replace, text)


def entry_store_path(values: Values, key: str) -> str:
    """The store path that holds *key*'s value: `/nix/store/...-hello` for `/nix/store/...-hello/bin/hello`."""
    value = values.paths.get(key)
    if value is None:
        raise PathsRefused(f"{KIND} {values.name} has no {key!r} for {values.system}")
    match = STORE_PATH_RE.match(value)
    if match is None:
        raise PathsRefused(f"{KIND} {values.name}: {key!r} is {value!r}, not a path in the store")
    return match.group()


@dataclasses.dataclass(frozen=True, slots=True)
class Substituted:
    """What changed in the container: its whole argv if any of it did, and the env entries that did."""

    args: list[str] | None
    env: dict[str, str]


def substitute_container(args: Sequence[str], env: Sequence[str], values: Values) -> Substituted:
    """The container's argv and env (`KEY=VALUE`, as NRI gives them) with the placeholders replaced."""
    new_args = [substitute(arg, values) for arg in args]
    changed_env: dict[str, str] = {}
    for entry in env:
        key, sep, value = entry.partition("=")
        if not sep:
            continue
        new = substitute(value, values)
        if new != value:
            changed_env[key] = new
    return Substituted(args=new_args if new_args != list(args) else None, env=changed_env)


@dataclasses.dataclass(frozen=True, slots=True)
class Owner:
    """An object whose pod template names a NixKubeBundle, and so keeps it alive."""

    api_version: str
    kind: str
    name: str
    uid: str

    def reference(self) -> dict[str, str]:
        return {"apiVersion": self.api_version, "kind": self.kind, "name": self.name, "uid": self.uid}


@dataclasses.dataclass(frozen=True, slots=True)
class Watched:
    """A kind that can name a NixKubeBundle, and where its pod template is: () for a Pod itself."""

    api_version: str
    kind: str
    plural: str
    template: tuple[str, ...]

    @property
    def annotations(self) -> tuple[str, ...]:
        return (*self.template, "metadata", "annotations")

    @property
    def spec(self) -> tuple[str, ...]:
        return (*self.template, "spec")

    @property
    def resource(self) -> str:
        """The kind as kr8s names it in a watch: `replicasets.apps`, or `pods` for the core group."""
        group, _, _ = self.api_version.rpartition("/")
        return f"{self.plural}.{group}" if group else self.plural


# A Deployment's old ReplicaSets and a DaemonSet's or StatefulSet's ControllerRevisions are the rollback history:
# while one names a resource, a rollback needs it. A CronJob makes Jobs later. A Pod counts only without a
# controller, which is on this list already.
WATCHED: Final = (
    Watched("v1", "Pod", "pods", ()),
    Watched("apps/v1", "ReplicaSet", "replicasets", ("spec", "template")),
    Watched("apps/v1", "ControllerRevision", "controllerrevisions", ("data", "spec", "template")),
    Watched("batch/v1", "Job", "jobs", ("spec", "template")),
    Watched("batch/v1", "CronJob", "cronjobs", ("spec", "jobTemplate", "spec", "template")),
)
CONTAINER_LISTS: Final = ("initContainers", "containers", "ephemeralContainers")


def _at(obj: Mapping[str, Any], path: Sequence[str]) -> Any:  # Any: JSON
    node: Any = obj
    for key in path:
        node = node.get(key) if isinstance(node, Mapping) else None
    return node


def image_names(spec: Any, namespace: str, port: int) -> set[str]:  # Any: a pod spec is JSON
    """The NixKubeBundles in *namespace* that the containers of *spec* name through `image`. An image that names
    another namespace or no resource is left out: NRI refuses the container."""
    names = set()
    for key in CONTAINER_LISTS:
        for container in (spec.get(key) if isinstance(spec, Mapping) else None) or []:
            image = container.get("image") if isinstance(container, Mapping) else None
            try:
                found = image_resource(image, port) if isinstance(image, str) else None
            except PathsRefused:
                continue
            if found is not None and found[0] == namespace:
                names.add(found[1])
    return names


def referenced(
    watched: Watched, obj: Mapping[str, Any], port: int
) -> tuple[str, tuple[str, ...], Owner] | None:  # Any: JSON from the API
    """The namespace and names of the NixKubeBundles *obj* names, through `PATHS_ANNOTATION` or through the
    images of its containers on the registry at *port*, and *obj* as their owner; None when it names none, or when it
    is a Pod that a workload owns, as that names them too."""
    metadata: Mapping[str, Any] = obj.get("metadata") or {}  # Any: JSON
    refs: list[Mapping[str, Any]] = metadata.get("ownerReferences") or []  # Any: JSON
    # pynixd's pod controls its build pods, and names no bundle of theirs.
    if watched.kind == "Pod" and any(ref.get("controller") and ref.get("kind") != "Pod" for ref in refs):
        return None
    namespace = str(metadata.get("namespace"))
    annotations = _at(obj, watched.annotations)
    value = annotations.get(PATHS_ANNOTATION) if isinstance(annotations, Mapping) else None
    names = image_names(_at(obj, watched.spec), namespace, port)
    if isinstance(value, str):
        # A malformed annotation names nothing here; NRI refuses the pod with the reason.
        with contextlib.suppress(PathsRefused):
            names.update(resource_names(value))
    if not names:
        return None
    owner = Owner(watched.api_version, watched.kind, str(metadata.get("name")), str(metadata.get("uid")))
    return namespace, tuple(sorted(names)), owner


def owner_patch(resource: Mapping[str, Any], owner: Owner) -> dict[str, Any] | None:  # Any: JSON
    """A merge patch that adds *owner* to the resource's owners, or None when it is one already. It carries the
    resourceVersion: a concurrent change conflicts, and the caller reads again."""
    metadata = resource.get("metadata", {})
    owners = list(metadata.get("ownerReferences") or [])
    if any(ref.get("uid") == owner.uid for ref in owners):
        return None
    owners.append(owner.reference())
    return {"metadata": {"resourceVersion": metadata.get("resourceVersion"), "ownerReferences": owners}}
