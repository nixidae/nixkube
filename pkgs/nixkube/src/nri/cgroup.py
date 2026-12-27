# SPDX-License-Identifier: Apache-2.0
"""A container that may divide its own cgroup, with no privilege. nixidae/nixidae#1544.

A runtime mounts `/sys/fs/cgroup` read-only in a container that is not privileged. A builder that runs many builds
bounds their memory together, below its own limit, and needs to make cgroups for that. The container has a cgroup
namespace of its own, so a writable mount shows it its own cgroup and what is below. The limits of the container and
of its pod sit on cgroups that the namespace may not write (`nsdelegate`, which systemd mounts the host's with).
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Final

import anyio

from nri import nri_pb2

DELEGATE_ANNOTATION: Final = "nixkube.nixidae.org/delegate-cgroup"
"""The name of the pod's container that gets it. Read in nixkube's own namespace alone."""

CGROUP: Final = "/sys/fs/cgroup"
ALL_PODS: Final = "/run/nixkube/kubepods"
"""Where the container finds the memory of all pods of its node: pynixd's ``pressure.shared_cgroup``."""
MEMORY_FILES: Final = ("memory.max", "memory.current", "memory.stat")
RECLAIM: Final = f"{CGROUP}/memory.reclaim"
PODS_RECLAIM: Final = f"{ALL_PODS}/memory.reclaim"
"""Where the container asks the kernel to free memory of all pods: pynixd's ``pressure.reclaim_file``. Whoever writes it can
take page cache from every pod, and swap them out. The builds in the container do not see it.

Not the node's own file: the kubelet can protect the memory of all pods together, and the kernel then takes from the node's
services alone (nixidae/nixidae#2276)."""
SWAP_SAVED: Final = "/run/nixkube-swap-hold"
"""A file of the node with what the settings were before a builder moved them. It goes with a reboot, as they do."""
SWAP_HOLD: Final = {
    "/run/nixkube/node/swappiness": "/proc/sys/vm/swappiness",
    "/run/nixkube/node/lru_gen": "/sys/kernel/mm/lru_gen/enabled",
    "/run/nixkube/node/swap-saved": SWAP_SAVED,
}
"""Where the container writes the node's own settings: pynixd's ``pressure.swap_hold``. The builder's next pod finds the
saved ones there too."""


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


async def node_files(host_root: Path, cgroup_parent: str) -> dict[str, str]:
    """The files of the node that the container writes, by where it finds them. *host_root* is the node's ``/``, and
    *cgroup_parent* the cgroup of the container's pod.

    Without those that this kernel lacks (``memory.reclaim`` came with Linux 5.19): a mount of nothing fails the container.
    """
    await anyio.Path(host_root / SWAP_SAVED.lstrip("/")).touch()
    files = {to: at for to, at in SWAP_HOLD.items() if at == SWAP_SAVED or await anyio.Path(at).exists()}
    pods = all_pods(cgroup_parent)
    if pods is not None and await anyio.Path(RECLAIM).exists():
        files[PODS_RECLAIM] = f"{CGROUP}/{pods}/memory.reclaim"
    return files


def delegation_mounts(cgroup_parent: str, *, writable: Mapping[str, str]) -> list[nri_pb2.Mount]:
    """The runtime's own mount of the cgroup, taken away and made again writable, and the memory of all pods.

    The kubelet limits the pods together, below the node's memory, and the container's namespace hides that limit. It
    gets three files of numbers, not the directory, which names every pod of the node.

    *writable* has a file of the node for each place where the container may write it: :func:`node_files`.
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
    options = ["bind", "rw", "nosuid", "noexec", "nodev"]
    return mounts + [
        nri_pb2.Mount(destination=to, type="bind", source=source, options=options) for to, source in writable.items()
    ]
