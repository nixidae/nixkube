# SPDX-License-Identifier: Apache-2.0
"""A pod's writable `/nix` on one of its emptyDirs, shared by its containers. nixidae/nixidae#1729.

The CSI farm with `storeVolume` (`csi/storedisk.py`) binds every closure path where kubelet sees it, in the
node's mount namespace. systemd makes a unit of each bind there, and under build-pod churn PID 1 stalled past its
watchdog and the node reset (nixidae/nixidae#1832). Here each container's mount worker binds the closure in a
namespace of its own and attaches the tree in the container's (`mount.py`), so the node's mount table holds none.

The pod names the emptyDir in `STORE_VOLUME_ANNOTATION` and its closure in `nixkube/pod` (the API server
refuses the `@<system>` form as an annotation key):

  - once per pod, the plugin writes the store's database for the closure and makes what each bind lands on;
  - for each container, the worker binds the closure read-only over the emptyDir's `store` and attaches the
    emptyDir at `/nix`, read-write.

The binds are per container and the emptyDir is one, so an output one container writes in the gaps between the
binds is there for the other. kubelet's disk walk of the emptyDir sees no bind: it counts the outputs alone.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread

from ..nix import init_database
from .farm import place
from .sandbox import KUBERNETES_NAME

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from nri import nri_pb2

STORE_VOLUME_ANNOTATION: Final = "nixkube.nixidae.org/store-volume"
"""The name of the pod's emptyDir that holds its `/nix`."""
NRI_STORE_LABEL: Final = "nixkube/nri-store"
"""`"true"` on a node whose plugin serves `STORE_VOLUME_ANNOTATION`; such a pod's template selects it."""
READY: Final = Path("var/nixkube/ready")
"""Written last in the emptyDir: the database and the bind targets are there. A plugin restart keeps it."""


class PodStoreRefused(ValueError):
    """A pod store this plugin will not make. The message says why, for the pod's event."""


@dataclass(frozen=True, slots=True)
class PodStore:
    disk: Path
    """The emptyDir, as this plugin sees it: what each container gets at `/nix`."""
    uid: int
    gid: int
    """The store's owner: the container's user."""


def pod_store_request(
    annotations: Mapping[str, str], pod_uid: str, container: nri_pb2.Container, pods: Path
) -> PodStore | None:
    """The pod store *container* gets, or `None` when its pod names none. *pods* is kubelet's pods directory.

    The emptyDir is found by kubelet's layout under the pod's own uid, not by a mount the pod's spec names: the
    annotation is the pod author's input, and the plugin writes there as root."""
    name = annotations.get(STORE_VOLUME_ANNOTATION)
    if name is None:
        return None
    if not KUBERNETES_NAME.fullmatch(name):
        raise PodStoreRefused(f"{STORE_VOLUME_ANNOTATION} {name!r} is no volume name")
    if not KUBERNETES_NAME.fullmatch(pod_uid):
        raise PodStoreRefused(f"the pod's uid {pod_uid!r} is no Kubernetes uid")
    # proto3 reads an unset uid as 0, and the store would be root's.
    if not container.HasField("user"):
        raise PodStoreRefused("the runtime gives no user for the container, so the store has no owner")
    disk = pods / pod_uid / "volumes" / "kubernetes.io~empty-dir" / name
    return PodStore(disk=disk, uid=container.user.uid, gid=container.user.gid)


def outside(closure: Collection[Path], wanted: Collection[Path]) -> list[Path]:
    """What a container names that the pod's store lacks: its database holds the pod's closure alone."""
    return sorted(set(wanted) - set(closure))


async def prepare_pod_store(store: PodStore, closure: list[Path]) -> bool:
    """Write the store's database and a target for each bind, once per pod. Answers whether it did.

    The caller holds the pod's lock: the pod's first container may already have the database open when the
    second asks, so a second write would pull it from under that container."""
    if not await anyio.Path(store.disk).is_dir():
        raise PodStoreRefused(f"the pod's emptyDir {store.disk} is not there: mount it in a container")
    # The plugin writes here as root, and the emptyDir is the pod's: a container that ran before this one could
    # have planted a link out of it. So a store is made only in an empty emptyDir, and a made one is only
    # checked. A container that runs beside this one, unprepared, can still race the writes below:
    # nixidae/nixidae#1835.
    if await anyio.Path(store.disk / READY).exists():
        await anyio.to_thread.run_sync(_refuse_links, store.disk)
        return False
    if await anyio.to_thread.run_sync(lambda: any(store.disk.iterdir())):
        raise PodStoreRefused(f"the pod wrote its emptyDir {store.disk} before the plugin made its store there")
    await anyio.Path(store.disk / "var/nix").mkdir(parents=True)
    await init_database(store.disk / "var/nix", set(closure))
    await anyio.to_thread.run_sync(_own_and_place, store, closure)
    return True


def _refuse_links(disk: Path) -> None:
    for name in ("store", "var"):
        if (disk / name).is_symlink():
            raise PodStoreRefused(f"the pod's {disk / name} is a link: the store's parts must be its own")


def _own_and_place(store: PodStore, closure: list[Path]) -> None:
    place(store.disk / "store", closure)
    own_store_disk(store.disk, store.uid, store.gid)
    ready = store.disk / READY
    ready.parent.mkdir(parents=True, exist_ok=True)
    ready.touch()


def own_store_disk(nix: Path, uid: int, gid: int) -> None:
    """Give the pod's user the store directory and the state under `var`.

    Not the store's entries: those become read-only binds of the node's store."""
    (nix / "store").mkdir(exist_ok=True)
    os.chown(nix / "store", uid, gid, follow_symlinks=False)
    os.chown(nix / "var", uid, gid, follow_symlinks=False)
    for directory, subdirs, files in os.walk(nix / "var"):
        for name in subdirs + files:
            os.lchown(Path(directory) / name, uid, gid)
