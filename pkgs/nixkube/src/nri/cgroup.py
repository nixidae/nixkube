# SPDX-License-Identifier: Apache-2.0
"""A container that may divide its own cgroup, with no privilege. nixidae/nixidae#1544.

A runtime mounts `/sys/fs/cgroup` read-only in a container that is not privileged. A builder that runs many builds
bounds their memory together, below its own limit, and needs to make cgroups for that. The container has a cgroup
namespace of its own, so a writable mount shows it its own cgroup and what is below. The limits of the container and
of its pod sit on cgroups that the namespace may not write (`nsdelegate`, which systemd mounts the host's with).
"""

from collections.abc import Mapping
from typing import Final

from nri import nri_pb2

DELEGATE_ANNOTATION: Final = "nixkube.nixidae.org/delegate-cgroup"
"""The name of the pod's container that gets it. Read in nixkube's own namespace alone."""

CGROUP: Final = "/sys/fs/cgroup"
ALL_PODS: Final = "/run/nixkube/kubepods"
"""Where the container finds the memory of all pods of its node: pynixd's ``pressure.shared_cgroup``."""
MEMORY_FILES: Final = ("memory.max", "memory.current", "memory.stat")


def delegates(annotations: Mapping[str, str], container: str, *, namespace: str, own_namespace: str) -> bool:
    return namespace == own_namespace and annotations.get(DELEGATE_ANNOTATION) == container


def all_pods(cgroup_parent: str) -> str | None:
    """The cgroup of all pods on the node, of the *cgroup_parent* of one; ``None`` when no part of it says so.

    ``/kubepods.slice/kubepods-burstable.slice/...`` with the systemd driver, ``/kubepods/burstable/...`` without it.
    """
    parts = cgroup_parent.strip("/").split("/")
    for at, part in enumerate(parts, 1):
        name = part.removesuffix(".slice")
        if name == "kubepods" or name.endswith("-kubepods"):
            return "/".join(parts[:at])
    return None


def delegation_mounts(cgroup_parent: str) -> list[nri_pb2.Mount]:
    """The runtime's own mount of the cgroup, taken away and made again writable, and the memory of all pods.

    The kubelet limits the pods together, below the node's memory, and the container's namespace hides that limit. It
    gets three files of numbers, not the directory, which names every pod of the node.
    """
    options = ["rw", "nosuid", "noexec", "nodev", "relatime"]
    mounts = [
        nri_pb2.Mount(destination=f"-{CGROUP}"),
        nri_pb2.Mount(destination=CGROUP, type="cgroup", source="cgroup", options=options),
    ]
    pods = all_pods(cgroup_parent)
    if pods is not None:
        mounts += [
            nri_pb2.Mount(
                destination=f"{ALL_PODS}/{name}",
                type="bind",
                source=f"{CGROUP}/{pods}/{name}",
                options=["bind", "ro", "nosuid", "noexec", "nodev"],
            )
            for name in MEMORY_FILES
        ]
    return mounts
