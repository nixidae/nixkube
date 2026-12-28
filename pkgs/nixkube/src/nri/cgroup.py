# SPDX-License-Identifier: Apache-2.0
"""A container that may divide its own cgroup, with no privilege. nixidae/nixidae#1544.

A runtime mounts `/sys/fs/cgroup` read-only in a container that is not privileged. A builder that runs many builds
bounds their memory together, below its own limit, and needs to make cgroups for that. The container has a cgroup
namespace of its own, so a writable mount shows it its own cgroup and what is below. The limits of the container and
of its pod sit on cgroups that the namespace may not write (`nsdelegate`, which systemd mounts the host's with).
"""

import fcntl
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Final

import anyio
import anyio.to_thread
import structlog

from nri import nri_pb2

from ..constants import MS_NODEV, MS_NOEXEC, MS_NOSUID
from ..mount_threads import in_mount_thread
from ..volume import is_mount, mount_tmpfs

DELEGATE_ANNOTATION: Final = "nixkube.nixidae.org/delegate-cgroup"
"""The name of the pod's container that gets it. Read in nixkube's own namespace alone."""
NODE_MEMORY_ANNOTATION: Final = "nixkube.nixidae.org/node-memory"
"""The name of the pod's container that writes files of the node: it frees memory of all pods, and holds the settings of
:data:`SWAP_HOLD` (`pynixd machine-memory`). It is not the one that builds: whoever writes :data:`PODS_RECLAIM` chooses
the amount, and may have every pod swapped out. Read in nixkube's own namespace alone. The container writes as the node's
uid 0, so its pod cannot have a user namespace."""

CGROUP: Final = "/sys/fs/cgroup"
ALL_PODS: Final = "/run/nixkube/kubepods"
"""Where the container finds the memory of all pods of its node: pynixd's ``pressure.others_cgroup``."""
MEMORY_FILES: Final = ("memory.max", "memory.current", "memory.stat")
RECLAIM: Final = f"{CGROUP}/memory.reclaim"
PODS_RECLAIM: Final = f"{ALL_PODS}/memory.reclaim"
"""Where the container of :data:`NODE_MEMORY_ANNOTATION` asks the kernel to free memory of all pods.

Not the node's own file: the kubelet can protect the memory of all pods together, and the kernel then takes from the node's
services alone (nixidae/nixidae#2276)."""
SAVED_AT: Final = "/var/lib/kubelet/plugins/nixkube-swap-hold"
"""A tmpfs for :data:`SWAP_SAVED` alone, so a builder that fills the file takes nothing from the node. It goes with a
reboot, as the settings do. Below the kubelet's directory, where a mount of this pod reaches the node."""
SAVED_OPTIONS: Final = "size=64k,nr_inodes=8,mode=0700"
SWAP_SAVED: Final = f"{SAVED_AT}/saved"
"""What the settings were before one of these containers moved them. Each of the node locks this one inode."""
SWAP_HOLD: Final = {
    "/run/nixkube/node/swappiness": "/proc/sys/vm/swappiness",
    "/run/nixkube/node/lru_gen": "/sys/kernel/mm/lru_gen/enabled",
    "/run/nixkube/node/swap-saved": SWAP_SAVED,
}
"""Where that container writes the node's own settings. The one of the builder's next pod finds the saved ones there too."""

HELD: Final = {
    "swappiness": (Path("/proc/sys/vm/swappiness"), 1, 200),
    "lru_gen": (Path("/sys/kernel/mm/lru_gen/enabled"), 0, 7),
}
"""Each setting by its name in :data:`SWAP_SAVED`: its file, its value while builds run, and the highest one that the kernel
takes. As in pynixd's ``builder/swap_hold.py``."""

_saved_lock = anyio.Lock()


def names(
    annotation: str, annotations: Mapping[str, str], container: str, *, namespace: str, own_namespace: str
) -> bool:
    """Whether *annotation* names *container*, in a pod that may use it."""
    return namespace == own_namespace and annotations.get(annotation) == container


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


def _mount_saved() -> None:
    """Mount :data:`SAVED_AT`, unless an earlier node pod did. Two at once make one mount: the caller holds a lock."""
    at = Path(SAVED_AT)
    at.mkdir(mode=0o700, exist_ok=True)
    if not is_mount(at):
        mount_tmpfs(at, SAVED_OPTIONS, MS_NOSUID | MS_NODEV | MS_NOEXEC)


async def _settings() -> dict[str, str]:
    """:data:`SWAP_HOLD` without what this kernel lacks: a mount of nothing fails the container."""
    async with _saved_lock:
        await in_mount_thread(_mount_saved)
        await anyio.Path(SWAP_SAVED).touch(mode=0o600)
    return {to: at for to, at in SWAP_HOLD.items() if at == SWAP_SAVED or await anyio.Path(at).exists()}


def _give_back() -> dict[str, int]:
    """What it wrote to the node, from :data:`SWAP_SAVED`."""
    if not Path(SWAP_SAVED).exists():
        return {}
    with Path(SWAP_SAVED).open("r+b") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        if not (text := file.read(4096)):
            return {}
        try:
            saved = json.loads(text)
        except (ValueError, RecursionError):
            saved = None
        if not isinstance(saved, dict):
            raise ValueError(f"{SWAP_SAVED} holds no settings: {text[:200]!r}")  # noqa: TRY004 -- the file's content
        given = {}
        for name, (path, held, most) in HELD.items():
            value = saved.get(name)
            # Another value than the held one is an administrator's.
            if type(value) is int and 0 <= value <= most and path.exists() and int(path.read_text(), 0) == held:
                path.write_text(str(value))
                given[name] = value
        file.truncate(0)
    return given


async def give_settings_back() -> None:
    """Write back what a container of :data:`NODE_MEMORY_ANNOTATION` held and left: one that is killed cannot, and none may
    follow it on the node.

    It does not ask whether another one runs. One whose builds run finds the values changed at its next step, saves them
    and holds them again. nixidae/nixidae#2369.
    """
    if given := await anyio.to_thread.run_sync(_give_back):
        structlog.get_logger("nixkube.nri.cgroup").info("node_settings_given_back", settings=given)


def _bind(to: str, source: str, *, write: bool) -> nri_pb2.Mount:
    options = ["bind", "rw" if write else "ro", "nosuid", "noexec", "nodev"]
    return nri_pb2.Mount(destination=to, type="bind", source=source, options=options)


def _all_pods_memory(cgroup_parent: str) -> list[nri_pb2.Mount]:
    """The memory of all pods, to read: files of numbers, not the directory, which names every pod of the node."""
    pods = all_pods(cgroup_parent)
    if pods is None:
        return []
    return [_bind(f"{ALL_PODS}/{name}", f"{CGROUP}/{pods}/{name}", write=False) for name in MEMORY_FILES]


async def node_memory_mounts(cgroup_parent: str) -> list[nri_pb2.Mount]:
    """What the container of :data:`NODE_MEMORY_ANNOTATION` gets: the memory of all pods to read and to free, and the
    settings to write.

    *cgroup_parent* is the cgroup of its pod. Without :data:`PODS_RECLAIM` where no cgroup holds all pods, or where the
    kernel has none (before Linux 5.19): the container says so, and stays.
    """
    mounts = _all_pods_memory(cgroup_parent)
    if mounts and await anyio.Path(RECLAIM).exists():
        mounts.append(_bind(PODS_RECLAIM, f"{CGROUP}/{all_pods(cgroup_parent)}/memory.reclaim", write=True))
    return mounts + [_bind(to, source, write=True) for to, source in (await _settings()).items()]


def delegation_mounts(cgroup_parent: str) -> list[nri_pb2.Mount]:
    """The runtime's own mount of the cgroup, taken away and made again writable, and the memory of all pods.

    The kubelet limits the pods together, below the node's memory, and the container's namespace hides that limit.
    It writes no file of the node.
    """
    options = ["rw", "nosuid", "noexec", "nodev", "relatime"]
    return [
        nri_pb2.Mount(destination=f"-{CGROUP}"),
        nri_pb2.Mount(destination=CGROUP, type="cgroup", source="cgroup", options=options),
        *_all_pods_memory(cgroup_parent),
    ]
