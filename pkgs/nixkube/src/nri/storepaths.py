# SPDX-License-Identifier: Apache-2.0
"""StorePaths: a resource that names store paths for each system, and placeholders in a pod spec that NRI
replaces with the node's own (RFC-009 Proposal 6, a prototype).

A pod names its resource with `PATHS_ANNOTATION`: one name for every container, or a JSON map from container name to
resource name, which leaves out a container it does not name. Its command, args and env values carry `nixkube.nixidae.org/KEY`
where a store path goes. The kubelet expands `$(VAR)` before NRI sees the container, so a placeholder in an env
value reaches the args as text, and is replaced there too. The key `result` is linked at `/nix/var/result`.

`spec.init.<system>` holds the system's root init (`rootinit.py`, RFC-009 Proposal 7). It is a map of its own, not a
key beside the paths: a CRD schema cannot give one key of a map a type of its own.
"""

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
KIND: Final = "StorePaths"
PLURAL: Final = "storepaths"
PATHS_ANNOTATION: Final = f"{GROUP}/paths"
KEY_ATTRIBUTE: Final = "storePathsKey"
"""A CSI volume attribute: the key of the pod's StorePaths whose store path is the volume's package. The pod
names its resource once, with `PATHS_ANNOTATION`, for NRI, CSI and the controller alike."""
RESULT_KEY: Final = "result"

PLACEHOLDER_RE: Final = re.compile(re.escape(GROUP) + r"/([A-Za-z_][A-Za-z0-9_]*)")
# A value is a store path or a path inside one: `lib.getExe` gives `/nix/store/...-hello/bin/hello`.
_VALUE_RE: Final = re.compile(STORE_PATH_RE.pattern + r"(/[^\x00]*)?")


class PathsRefused(ValueError):
    """The resource or a placeholder cannot give this container a store path. The message reaches the pod."""


@dataclasses.dataclass(frozen=True, slots=True)
class Values:
    """One system's entries of a StorePaths resource."""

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
    """An object whose pod template names a StorePaths resource, and so keeps it alive."""

    api_version: str
    kind: str
    name: str
    uid: str

    def reference(self) -> dict[str, str]:
        return {"apiVersion": self.api_version, "kind": self.kind, "name": self.name, "uid": self.uid}


@dataclasses.dataclass(frozen=True, slots=True)
class Watched:
    """A kind that can name a StorePaths resource, and where its pod template's annotations are."""

    api_version: str
    kind: str
    plural: str
    annotations: tuple[str, ...]

    @property
    def resource(self) -> str:
        """The kind as kr8s names it in a watch: `replicasets.apps`, or `pods` for the core group."""
        group, _, _ = self.api_version.rpartition("/")
        return f"{self.plural}.{group}" if group else self.plural


# A Deployment's old ReplicaSets and a DaemonSet's or StatefulSet's ControllerRevisions are the rollback history:
# while one names a resource, a rollback needs it. A CronJob makes Jobs later. A Pod counts only without a
# controller, which is on this list already.
WATCHED: Final = (
    Watched("v1", "Pod", "pods", ("metadata", "annotations")),
    Watched("apps/v1", "ReplicaSet", "replicasets", ("spec", "template", "metadata", "annotations")),
    Watched(
        "apps/v1", "ControllerRevision", "controllerrevisions", ("data", "spec", "template", "metadata", "annotations")
    ),
    Watched("batch/v1", "Job", "jobs", ("spec", "template", "metadata", "annotations")),
    Watched("batch/v1", "CronJob", "cronjobs", ("spec", "jobTemplate", "spec", "template", "metadata", "annotations")),
)


def referenced(
    watched: Watched, obj: Mapping[str, Any]
) -> tuple[str, tuple[str, ...], Owner] | None:  # Any: JSON from the API
    """The namespace and names of the StorePaths resources *obj* names, and *obj* as their owner; None when it
    names none, or when it is a Pod that a controller owns."""
    metadata: Mapping[str, Any] = obj.get("metadata") or {}  # Any: JSON
    if watched.kind == "Pod" and any(ref.get("controller") for ref in metadata.get("ownerReferences") or []):
        return None
    node: Any = obj
    for key in watched.annotations:
        node = node.get(key) if isinstance(node, Mapping) else None
    value = node.get(PATHS_ANNOTATION) if isinstance(node, Mapping) else None
    if not isinstance(value, str):
        return None
    try:
        names = resource_names(value)
    except PathsRefused:
        return None
    owner = Owner(watched.api_version, watched.kind, str(metadata.get("name")), str(metadata.get("uid")))
    return str(metadata.get("namespace")), names, owner


def owner_patch(resource: Mapping[str, Any], owner: Owner) -> dict[str, Any] | None:  # Any: JSON
    """A merge patch that adds *owner* to the resource's owners, or None when it is one already. It carries the
    resourceVersion: a concurrent change conflicts, and the caller reads again."""
    metadata = resource.get("metadata", {})
    owners = list(metadata.get("ownerReferences") or [])
    if any(ref.get("uid") == owner.uid for ref in owners):
        return None
    owners.append(owner.reference())
    return {"metadata": {"resourceVersion": metadata.get("resourceVersion"), "ownerReferences": owners}}
