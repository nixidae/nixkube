# SPDX-License-Identifier: Apache-2.0
"""NRI pod annotation parsing for Nix store mounts and RW /nix configuration."""

import json
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Final

from nri import nri_pb2

from ..store import RESULT_ANNOTATION, STORE_PATH_RE, extract_store_paths

# Annotations from protobuf are ScalarMap[str, str], which implements Mapping.
# Using Mapping keeps us compatible with both protobuf types and plain dicts (tests).
Annotations = Mapping[str, str]

RESULT_LINK: Final = Path("/nix/var/result")


class ResultRefused(ValueError):
    """The result annotation is malformed, or names no build of the container for this node."""


def parse_results(annotations: Annotations) -> dict[str, dict[str, Path]]:
    """`RESULT_ANNOTATION`, parsed and checked: `{}` when the pod has none."""
    raw = annotations.get(RESULT_ANNOTATION)
    if raw is None:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ResultRefused(f"{RESULT_ANNOTATION} is not JSON: {error}") from error
    if not isinstance(value, dict):
        raise ResultRefused(f"{RESULT_ANNOTATION} is not a map from container to system to store path")
    results: dict[str, dict[str, Path]] = {}
    for container, systems in value.items():
        if not isinstance(systems, dict) or not systems:
            raise ResultRefused(f"{RESULT_ANNOTATION}: {container!r} is not a map from system to store path")
        for system, path in systems.items():
            if not isinstance(path, str) or not STORE_PATH_RE.fullmatch(path):
                raise ResultRefused(f"{RESULT_ANNOTATION}: {container!r} names {path!r} for {system}, not a store path")
        results[container] = {system: Path(path) for system, path in systems.items()}
    return results


def container_result(annotations: Annotations, container: str, system: str) -> Path | None:
    """The store path to link at `RESULT_LINK` in *container* on a *system* node, or None when the pod names none
    for it. A container in the map with no build for *system* is refused: it would start without its program."""
    systems = parse_results(annotations).get(container)
    if systems is None:
        return None
    if system not in systems:
        raise ResultRefused(
            f"{RESULT_ANNOTATION} names no build of {container!r} for {system}, only for {', '.join(sorted(systems))}"
        )
    return systems[system]


def pod_store_result(annotations: Annotations, system: str) -> Path | None:
    """The store path to link at `RESULT_LINK` in a pod store, which is one `/nix` for every container of the pod:
    so it holds the result of one container at most."""
    results = parse_results(annotations)
    if len(results) > 1:
        raise ResultRefused(
            f"{RESULT_ANNOTATION} names {len(results)} containers, and a pod store is one /nix for the pod,"
            " so it holds one result"
        )
    for container in results:
        return container_result(annotations, container, system)
    return None


def _iter_annotations(annotations: Annotations, target: str, system: str) -> Iterator[str]:
    """Yield annotation values for nixkube/{target}(@{system})?(-{index})? annotations.

    Annotations without @system apply to all systems. System-qualified annotations
    (@system) are only yielded when system matches.

    The optional -index suffix (always last) allows multiple annotations for the same
    target (e.g., nixkube/pod-1, nixkube/pod-2) and is ignored by the parser.
    """
    pattern = re.compile(rf"^nixkube/{re.escape(target)}(@{re.escape(system)}|)(-.*|)$")
    return (value for key, value in annotations.items() if pattern.fullmatch(key))


def extract_container_store_paths(req: nri_pb2.CreateContainerRequest, system: str) -> set[Path]:
    """Extract Nix store paths from an NRI CreateContainerRequest.

    Scans container env, args, and pod annotations with nixkube/pod or
    nixkube/{container-name} prefixes. System-specific annotations (@{system})
    are only included when they match the current system; unqualified annotations
    apply to all systems.
    """
    annotation_values = [
        *_iter_annotations(req.pod.annotations, "pod", system),
        *_iter_annotations(req.pod.annotations, req.container.name, system),
    ]
    return extract_store_paths([*req.container.env, *req.container.args, *annotation_values])


def extract_pod_store_paths(annotations: Annotations, system: str) -> set[Path]:
    """The store paths of the pod's own annotations (`nixkube/pod`), and of no container's: a pod store holds one
    closure for every container (`pod_store.py`)."""
    return extract_store_paths(list(_iter_annotations(annotations, "pod", system)))


def extract_store_closure_paths(annotations: Annotations, container: str, system: str, prefix: str) -> set[Path]:
    """The roots of *container*'s pod store: its own `<prefix><container>` annotation, else the pod's."""
    own = annotations.get(prefix + container)
    if own is not None:
        return extract_store_paths([own])
    return extract_pod_store_paths(annotations, system)


def _parse_store_mounts_for_name(pod_annotations: Annotations, target_name: str, system: str) -> dict[Path, Path]:
    """
    Parse store mount annotations matching a specific name (container name or "pod" for wildcard).

    Annotations format: nixkube/{target-name}(@{system})?(-{index})?: /path/in/container=/source
    - system: optional, filters annotation to specific system (e.g., x86_64-linux, aarch64-linux)
    - index: optional, allows multiple mounts per target (ignored by parser)
    - source: auto-detected as store path, flake reference, or nix expression

    For wildcard (target_name="pod"):
      nixkube/pod-1: /etc/ssl/certs=/nix/store/cacert-1.0/etc/ssl/certs
      nixkube/pod@x86_64-linux-2: /etc/passwd=/nix/store/fakeNss-x86/etc/passwd

    For container (target_name="myapp"):
      nixkube/myapp@aarch64-linux-1: /etc/ssl=/nix/store/cacert-aarch64/etc/ssl

    Returns: {Path("/path/in/container"): Path("/nix/store/.../package")}
    Annotations without @system apply to all systems.
    """
    return {
        Path(container_path): Path(source)
        for value in _iter_annotations(pod_annotations, target_name, system)
        if "=" in value
        for container_path, source in [value.split("=", 1)]
    }


def parse_nix_rw(pod_annotations: Annotations, container_name: str, system: str) -> bool:
    """Return True if this container should get a read-write /nix overlayfs.

    Container-specific annotation takes precedence over the pod-wide default,
    including an explicit "false" to opt a single container out of pod-wide RW.

    Supports system-specific variants with @{system} suffix.

    Annotations:
      nixkube/pod-rw: "true"                 — all containers get RW /nix
      nixkube/pod-rw@x86_64-linux: "true"   — all containers get RW /nix on x86_64
      nixkube/{container-name}-rw: "true"   — only this container gets RW /nix
      nixkube/{container-name}-rw@aarch64-linux: "false" — this container stays RO on aarch64
    """
    container_values = list(_iter_annotations(pod_annotations, f"{container_name}-rw", system))
    if container_values:
        return any(v == "true" for v in container_values)
    return any(v == "true" for v in _iter_annotations(pod_annotations, "pod-rw", system))


def parse_nix_exclude(pod_annotations: Annotations, container_name: str, system: str) -> bool:
    """Return True if this container wants no injection at all.

    **For a container that brings its own store.** `CreateContainer` already
    stands down when `/nix` is mounted, and that check cannot serve a
    container whose store is somewhere else. `appstarter-init` is the case
    this exists for: it mounts the claim at `/nix-volume`, realises the
    closure into it as a chroot store, and must keep the image's own `/nix`
    visible, because that is where its fallback copy lives (issue #49). So it
    can neither mount `/nix` nor be injected into.

    Without an opt-out, NRI reads `APPSTARTER_WANTED` out of that container's
    environment and realises pynixd's closure into the *node's* store, whose
    only substituter is the pynixd this pod is starting. That is issue #27's
    cycle, and it wedged a cluster for a day. Issue #55.

    Same shape as `parse_nix_rw`: container-specific wins over pod-wide,
    including an explicit "false" to opt one container back in.

    Annotations:
      nixkube/pod-exclude: "true"                  — no container is injected into
      nixkube/{container-name}-exclude: "true"     — only this one is left alone
      nixkube/{container-name}-exclude@x86_64-linux: "false" — back in, on x86_64
    """
    container_values = list(_iter_annotations(pod_annotations, f"{container_name}-exclude", system))
    if container_values:
        return any(v == "true" for v in container_values)
    return parse_pod_exclude(pod_annotations, system)


def parse_pod_exclude(pod_annotations: Annotations, system: str) -> bool:
    """Return True if the pod as a whole wants no injection: `nixkube/pod-exclude`.

    The CSI driver reads it too: a volume belongs to the pod, so it then
    holds its own package only, and none of the store paths the spec names.
    """
    return any(v == "true" for v in _iter_annotations(pod_annotations, "pod-exclude", system))


def parse_store_mounts(pod_annotations: Annotations, container_name: str, system: str) -> dict[Path, Path]:
    """
    Parse store mount annotations from pod metadata with system filtering.

    Supports annotation patterns:
    1. Pod-wide (apply to all containers):  nixkube/pod: /etc/ssl=/source
    2. Container-specific (overrides pod-wide): nixkube/container-name: /etc/ssl=/source
    3. System-specific variants with @{system} suffix

    Source is auto-detected: store path, flake reference, or nix expression.

    Example annotations:
      nixkube/pod: /etc/ssl/certs=/nix/store/abc-cacert-1.0/etc/ssl/certs
      nixkube/pod@x86_64-linux: /etc/passwd=/nix/store/fakeNss-x86/etc/passwd
      nixkube/myapp@aarch64-linux-1: /etc/ssl=/nix/store/cacert-aarch64

    Returns dict: {Path("/path/in/container"): Path("/source")}
    - Container-specific annotations override pod-wide annotations for the same path
    - System-specific annotations apply only to matching system
    - Annotations without @system apply to all systems
    """
    # Container-specific overrides pod-wide for the same path
    return {
        **_parse_store_mounts_for_name(pod_annotations, "pod", system),
        **_parse_store_mounts_for_name(pod_annotations, container_name, system),
    }
