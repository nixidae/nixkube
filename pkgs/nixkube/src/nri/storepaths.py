# SPDX-License-Identifier: Apache-2.0
"""StorePaths: a resource that names store paths for each system, and placeholders in a pod spec that NRI
replaces with the node's own (RFC-009 Proposal 6, a prototype).

A pod names its resource with `PATHS_ANNOTATION`. Its command, args and env values carry `nixkube.nixidae.org/KEY`
where a store path goes. The kubelet expands `$(VAR)` before NRI sees the container, so a placeholder in an env
value reaches the args as text, and is replaced there too. The key `result` is linked at `/nix/var/result`.
"""

import dataclasses
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from ..store import STORE_PATH_RE

GROUP: Final = "nixkube.nixidae.org"
VERSION: Final = f"{GROUP}/v1alpha1"
KIND: Final = "StorePaths"
PLURAL: Final = "storepaths"
PATHS_ANNOTATION: Final = f"{GROUP}/paths"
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
    owned_by_pods: bool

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
    return Values(name=name, system=system, paths=dict(paths), owned_by_pods=bool(spec.get("ownedByPods", False)))


def substitute(text: str, values: Values) -> str:
    """*text* with every placeholder replaced. A placeholder the resource does not hold is refused."""

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = values.paths.get(key)
        if value is None:
            raise PathsRefused(f"{KIND} {values.name} has no {key!r} for {values.system}")
        return value

    return PLACEHOLDER_RE.sub(replace, text)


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


def owner_patch(resource: Mapping[str, Any], pod_name: str, pod_uid: str) -> dict[str, Any] | None:  # Any: JSON
    """A merge patch that adds the pod to the resource's owners, or None when it is one already. It carries the
    resourceVersion: two nodes that add a pod at once conflict, and the loser reads again."""
    metadata = resource.get("metadata", {})
    owners = list(metadata.get("ownerReferences") or [])
    if any(owner.get("uid") == pod_uid for owner in owners):
        return None
    owners.append({"apiVersion": "v1", "kind": "Pod", "name": pod_name, "uid": pod_uid})
    return {"metadata": {"resourceVersion": metadata.get("resourceVersion"), "ownerReferences": owners}}
