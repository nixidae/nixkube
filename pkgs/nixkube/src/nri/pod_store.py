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

import multiprocessing
import os
import queue
import shutil
import tempfile
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread

from ..constants import CSI_ROOT
from ..nix import init_database
from . import workers
from .sandbox import KUBERNETES_NAME

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from nri import nri_pb2

STORE_VOLUME_ANNOTATION: Final = "nixkube.nixidae.org/store-volume"
"""The name of the pod's emptyDir that holds its `/nix`."""
CONTAINER_VOLUME_PREFIX: Final = "nixkube.nixidae.org/store-volume."
"""`<prefix><container>`: that container's own emptyDir, in place of `STORE_VOLUME_ANNOTATION`."""
CONTAINER_CLOSURE_PREFIX: Final = "nixkube.nixidae.org/store."
"""`<prefix><container>`: that container's closure, in place of `nixkube/pod`. Not a `nixkube/` key: those are
parsed as the container's paths and store mounts (`annotations.py`)."""
SEES_PREFIX: Final = "nixkube.nixidae.org/sees."
"""`<prefix><container>: <other>:<destination>`: the container also gets *other*'s store, read-write, at
*destination*. A build pod's controller sees its build container's `/nix` this way."""
NRI_STORE_LABEL: Final = "nixkube/nri-store"
"""`"true"` on a node whose plugin serves `STORE_VOLUME_ANNOTATION`; such a pod's template selects it."""
READY: Final = Path("var/nixkube/ready")
"""Written last in the emptyDir: the database and the bind targets are there. A plugin restart keeps it."""
STAGING: Final = CSI_ROOT / "pod-stores"
"""Where a pod store's database is written first, where only root reaches."""


class PodStoreRefused(ValueError):
    """A pod store this plugin will not make. The message says why, for the pod's event."""


@dataclass(frozen=True, slots=True)
class PodStore:
    disk: Path
    """The emptyDir, as this plugin sees it: what each container gets at `/nix`."""
    uid: int
    gid: int
    """The store's owner: the container's user."""
    sees: SeenStore | None = None
    """Another container's store, attached here too."""
    binds: tuple[tuple[Path, Path], ...] = ()
    """(file in the node's store, destination): read-only files outside `/nix`, as a build sandbox's `/bin/sh`."""
    result: Path | None = None
    """Linked at `var/result`: the pod's one entry of `RESULT_ANNOTATION`, as the store is one for the pod."""


def pod_store_request(
    annotations: Mapping[str, str], pod_uid: str, container: nri_pb2.Container, pods: Path
) -> PodStore | None:
    """The pod store *container* gets, or `None` when its pod names none. *pods* is kubelet's pods directory.

    The emptyDir is found by kubelet's layout under the pod's own uid, not by a mount the pod's spec names: the
    annotation is the pod author's input, and the plugin writes there as root."""
    key = CONTAINER_VOLUME_PREFIX + container.name
    if key not in annotations:
        key = STORE_VOLUME_ANNOTATION
    if key not in annotations:
        return None
    return _store_on(key, annotations[key], pod_uid, container, pods)


def _store_on(key: str, name: str, pod_uid: str, container: nri_pb2.Container, pods: Path) -> PodStore:
    if not KUBERNETES_NAME.fullmatch(name):
        raise PodStoreRefused(f"{key} {name!r} is no volume name")
    if not KUBERNETES_NAME.fullmatch(pod_uid):
        raise PodStoreRefused(f"the pod's uid {pod_uid!r} is no Kubernetes uid")
    # proto3 reads an unset uid as 0, and the store would be root's.
    if not container.HasField("user"):
        raise PodStoreRefused("the runtime gives no user for the container, so the store has no owner")
    disk = pods / pod_uid / "volumes" / "kubernetes.io~empty-dir" / name
    return PodStore(disk=disk, uid=container.user.uid, gid=container.user.gid)


@dataclass(frozen=True, slots=True)
class SeenStore:
    """Another container's store, attached in this one too (`SEES_PREFIX`)."""

    store: PodStore
    """On the other container's emptyDir, owned by this container's user: both must run as one user."""
    container: str
    """Whose store it is: its closure is that container's (`CONTAINER_CLOSURE_PREFIX`)."""
    destination: Path
    roots: frozenset[Path] = frozenset()
    """The roots of the other container's closure; the caller fills them (`extract_store_closure_paths`)."""


def seen_store(
    annotations: Mapping[str, str], pod_uid: str, container: nri_pb2.Container, pods: Path
) -> SeenStore | None:
    """The other container's store *container* also gets, or `None`."""
    key = SEES_PREFIX + container.name
    value = annotations.get(key)
    if value is None:
        return None
    other, _, destination = value.partition(":")
    if not KUBERNETES_NAME.fullmatch(other) or other == container.name:
        raise PodStoreRefused(f"{key} names no other container: {value!r}")
    path = Path(destination)
    if not path.is_absolute() or ".." in path.parts or path == Path("/") or Path("/nix") in (path, *path.parents):
        raise PodStoreRefused(f"{key} needs an absolute destination outside /nix: {value!r}")
    volume_key = CONTAINER_VOLUME_PREFIX + other
    if volume_key not in annotations:
        raise PodStoreRefused(f"{key} names {other!r}, which has no store of its own ({volume_key})")
    store = _store_on(volume_key, annotations[volume_key], pod_uid, container, pods)
    return SeenStore(store=store, container=other, destination=path)


def outside(closure: Collection[Path], wanted: Collection[Path]) -> list[Path]:
    """What a container names that the pod's store lacks: its database holds the pod's closure alone."""
    return sorted(set(wanted) - set(closure))


async def prepare_pod_store(store: PodStore, closure: list[Path]) -> bool:
    """Write the store's database and a target for each bind, once per pod. Answers whether it did.

    The caller holds the pod's lock: the pod's first container may already have the database open when the
    second asks, so a second write would pull it from under that container.

    The emptyDir is the pod's, and a container of it may run while this does: anything it links there can point
    anywhere on the node. So root writes nothing there. The database goes to a directory only root reaches,
    and a process that is chrooted into the emptyDir and runs as the pod's user copies it in and places the
    bind targets (`fill`). A link then resolves inside the emptyDir, and the writes are the pod's own
    (nixidae/nixidae#1835)."""
    if not await anyio.Path(store.disk).is_dir():
        raise PodStoreRefused(f"the pod's emptyDir {store.disk} is not there: mount it in a container")
    # A link counts: a pod that fakes the marker loses its own database, and nothing is written.
    if await anyio.to_thread.run_sync(os.path.lexists, store.disk / READY):
        # A second container of another user could not write its outputs, and a seen store is its owner's.
        try:
            owner = (await anyio.Path(store.disk / "store").lstat()).st_uid
        except FileNotFoundError:
            return False
        if owner != store.uid:
            raise PodStoreRefused(
                f"the store on {store.disk.name} is uid {owner}'s, and this container runs as {store.uid}"
            )
        return False
    entries = await anyio.to_thread.run_sync(placements, closure)
    await anyio.Path(STAGING).mkdir(parents=True, exist_ok=True)
    staging = Path(await anyio.to_thread.run_sync(lambda: tempfile.mkdtemp(dir=STAGING)))
    try:
        await anyio.Path(staging / "var/nix").mkdir(parents=True)
        await init_database(staging / "var/nix", set(closure))
        await fill_as_owner(store, staging, entries)
    finally:
        await anyio.to_thread.run_sync(lambda: shutil.rmtree(staging))
    return True


@dataclass(frozen=True, slots=True)
class Entry:
    """A bind target to place in the store: what the store path is, read before the writer is confined."""

    name: str
    kind: str
    """`"dir"`, `"file"` or `"link"`."""
    link: str = ""


def placements(closure: list[Path]) -> list[Entry]:
    entries = []
    for source in closure:
        if source.is_symlink():
            entries.append(Entry(source.name, "link", os.readlink(source)))
        elif source.is_dir():
            entries.append(Entry(source.name, "dir"))
        elif source.is_file():
            entries.append(Entry(source.name, "file"))
        else:
            raise PodStoreRefused(f"store path is not there: {source}")
    return entries


def fill(
    disk: Path,
    staging: Path,
    entries: list[Entry],
    uid: int,
    gid: int,
    result: Path | None = None,
    *,
    confine: bool = True,
) -> None:
    """Copy the staged `var/nix` into *disk*, place each entry under `store`, link *result* at `var/result`, and
    write `READY`.

    Confined: chrooted into *disk* and running as *uid*, so this process can reach nothing outside it, whatever
    links the pod made. Not confined is for a test only: it writes relative to *disk*, links followed."""
    # Read while root: the staging directory is root's alone, and the pod's user cannot open it.
    tree = _read_tree(staging)
    here = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
    try:
        if confine:
            os.chroot(disk)
            os.chdir("/")
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
        else:
            os.chdir(disk)
        for relative, content in tree.items():
            if content is None:
                relative.mkdir(parents=True, exist_ok=True)
                continue
            descriptor = os.open(relative, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
            with os.fdopen(descriptor, "wb") as writer:
                writer.write(content)
        Path("store").mkdir(exist_ok=True)
        for entry in entries:
            target = Path("store") / entry.name
            if os.path.lexists(target):
                continue
            if entry.kind == "link":
                target.symlink_to(entry.link)
            elif entry.kind == "dir":
                target.mkdir()
            else:
                target.touch()
        if result is not None and not os.path.lexists("var/result"):
            Path("var").mkdir(exist_ok=True)
            Path("var/result").symlink_to(result)
        READY.parent.mkdir(parents=True, exist_ok=True)
        READY.touch()
    finally:
        if not confine:
            os.fchdir(here)
        os.close(here)


def _read_tree(root: Path) -> dict[Path, bytes | None]:
    """Each directory (`None`) and file under *root*, relative to it, parents first. A database is small."""
    tree: dict[Path, bytes | None] = {}
    for directory, _subdirs, files in os.walk(root):
        relative = Path(directory).relative_to(root)
        tree[relative] = None
        for name in files:
            tree[relative / name] = (Path(directory) / name).read_bytes()
    return tree


def _fill_worker(
    disk: Path,
    staging: Path,
    entries: list[Entry],
    uid: int,
    gid: int,
    result: Path | None,
    result_queue: multiprocessing.Queue[Exception | None],
) -> None:
    try:
        fill(disk, staging, entries, uid, gid, result)
        result_queue.put(None)
    except Exception as error:  # noqa: BLE001 -- forwarded to the parent process through the queue, traceback attached
        error.__notes__ = [traceback.format_exc()]
        result_queue.put(error)


async def fill_as_owner(store: PodStore, staging: Path, entries: list[Entry]) -> None:
    """`fill`, confined, in a process of its own: chroot and setuid are for the whole process, and the daemon
    must keep both. Forked from the forkserver, as the mount worker is (`workers.py`)."""
    context = workers.CONTEXT
    result_queue: multiprocessing.Queue[Exception | None] = context.Queue()
    process = context.Process(
        target=_fill_worker,
        args=(store.disk, staging, entries, store.uid, store.gid, store.result, result_queue),
        daemon=True,
    )
    process.start()
    await anyio.to_thread.run_sync(process.join, abandon_on_cancel=True)  # type: ignore[call-arg]  # zuban-bug: run_sync counts defaulted parameters
    try:
        result = result_queue.get_nowait()
    except queue.Empty:
        raise PodStoreRefused(f"the pod store's writer left no result (exit code {process.exitcode})") from None
    if result is not None:
        raise result


def own_store_disk(nix: Path, uid: int, gid: int) -> None:
    """Give the pod's user the store directory and the state under `var`.

    Not the store's entries: those become read-only binds of the node's store."""
    (nix / "store").mkdir(exist_ok=True)
    os.chown(nix / "store", uid, gid, follow_symlinks=False)
    os.chown(nix / "var", uid, gid, follow_symlinks=False)
    for directory, subdirs, files in os.walk(nix / "var"):
        for name in subdirs + files:
            os.lchown(Path(directory) / name, uid, gid)
