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


def delegates(annotations: Mapping[str, str], container: str, *, namespace: str, own_namespace: str) -> bool:
    return namespace == own_namespace and annotations.get(DELEGATE_ANNOTATION) == container


def delegation_mounts() -> list[nri_pb2.Mount]:
    """The runtime's own mount of the cgroup, taken away and made again writable."""
    options = ["rw", "nosuid", "noexec", "nodev", "relatime"]
    return [
        nri_pb2.Mount(destination=f"-{CGROUP}"),
        nri_pb2.Mount(destination=CGROUP, type="cgroup", source="cgroup", options=options),
    ]
