# SPDX-License-Identifier: Apache-2.0

"""Mount /nix and FHS store paths into a running container's mount namespace.

## Approach

/nix is mounted by one of two mechanisms, chosen by whether this container
gets a bind farm (`NRI_BIND_FARM`, issue #65) and whether it asked for
read-write access (nixkube/pod-rw or nixkube/{container}-rw):

  Farm: the worker unshares its own mount namespace and binds one read-only
    mount per closure path into volume_root/nix/store. `fs.mount-max` is
    100,000 per namespace, so this cannot happen in the daemon -- 2443 mounts
    per closure would cap it at about 40 containers. open_tree(2) with
    AT_RECURSIVE clones the whole tree onto a detached fd, move_mount(2)
    attaches it at /nix, and the namespace dies with the worker.

    Read-write is the same farm. Nix never mutates an existing store path, so
    the writable part is the gaps between the mounts, on the volume's own
    disk. Read-only adds mount_setattr(MOUNT_ATTR_RDONLY, AT_RECURSIVE) over
    the tree, because MS_REMOUNT|MS_RDONLY covers the top mount alone.

    Never an overlay lower layer: overlayfs does not follow submounts in one,
    so a farm used that way presents empty directories.

  Hardlink tree (NRI_BIND_FARM=false): the tree is already filled on disk.
    RO clones it with open_tree and remounts read-only; RW builds a detached
    overlayfs fd with fsopen/fsconfig/fsmount over
    lowerdir=volume_root/nix, upperdir=volume_root/upper,
    workdir=volume_root/work, pre-created by prepare_volume.

Read-write in a user namespace of its own (`hostUsers: false`): every layer
is the host root's, which maps to nobody inside, so the container's root
could write nothing. The kernel refuses to idmap an overlay, so each
presentation fixes what it writes to. composefs idmaps the image's EROFS
mount, the hardlink tree idmaps its lower directory (a chown would reach the
node's store through the hardlinks), and the farm chowns the volume's own
tree. The upper directory is chowned to the container's root, never
idmapped: the kernel then mounts the overlay read-only.

For FHS store mounts we use the traditional mount(2) MS_BIND approach,
read-only, executed inside the container namespace after /nix is attached so
that /nix/store/... paths are reachable as bind-mount sources. The source is
held to the store (nixidae/security#31).

Note on syscall families: open_tree/move_mount and fsopen/fsconfig/fsmount serve
distinct purposes and always coexist — open_tree clones an existing mount tree
(the new-API equivalent of MS_BIND), while fsopen creates a new filesystem instance
(overlay, tmpfs, etc.). There is no fsopen("bind"). The meaningful future migration
for store mounts is therefore open_tree+move_mount, not fsopen: grabbing the mount
fds before setns would remove the ordering constraint where /nix must be mounted
first so /nix/store/... sources are visible.

## Execution context

When our createRuntime hook fires the container init process is alive with its
mount namespace established. pivot_root has NOT happened yet — the container's
root is still the host root. We use the fchdir+chroot trick to enter the
container's rootfs: open an O_PATH fd to the rootfs before setns (while the
host path is accessible), then fchdir+chroot after setns. The rootfs is the
bundle's `config.json` `root.path`, not `{bundle}/rootfs`: containerd puts it
there, CRI-O keeps it in containers-storage. See `rootfs_of`.

## Why a process of its own

setns(2) affects the calling thread's namespace, which would contaminate the
asyncio event-loop thread. fork is unsafe inside asyncio. The worker is forked
from a forkserver (`workers.py`), which never ran the event loop, and all state
is passed explicitly via picklable arguments.

## Worker sequence

  0. farm           — unshare(CLONE_NEWNS), make / private, bind the closure
                      read-only into volume_root/nix/store. Farm only.
  1. /nix mount fd  — while the source paths are still visible:
       farm or RO: open_tree clone (AT_RECURSIVE carries the farm)
       RW hardlink: fsopen("overlay") → fsconfig(lowerdir/upper/work) →
                    CMD_CREATE → fsmount
  2. rootfs fd      — O_PATH to the rootfs while in daemonset namespace
  3. setns          — enter container mount namespace
  4. fchdir+chroot  — pivot into container rootfs
  5. move_mount     — attach /nix fd. RO then goes read-only:
                      mount_setattr(AT_RECURSIVE) for a farm, so the bound
                      paths under it are covered too; MS_REMOUNT otherwise.
  5b. root init     — the NixKubeBundle's init (`rootinit.py`), after /nix,
                      so nothing it makes can land under /nix.
  6. MS_BIND        — bind each FHS store path (read-write) inside container;
                      sources resolved after step 5 so /nix/store/... is visible.
                      (Future: open_tree+move_mount before setns removes this dependency)
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import multiprocessing
import os
import queue
import stat
import traceback
from functools import cache
from pathlib import Path
from typing import TypedDict

import anyio.to_thread
import structlog

from ..constants import (
    CSI_ROOT,
    HOST_PROC_PATH,
    MNT_DETACH,
    MS_BIND,
    MS_RDONLY,
    MS_REC,
    MS_REMOUNT,
)
from ..csi.composefs import BASEDIR, compose
from ..mountattr import (
    bind_idmapped,
    own_tree,
    own_upper,
    set_readonly,
    set_readonly_detached,
    user_namespace_of,
)
from . import rootinit, workers
from .annotations import NIX_STORE
from .farm import build_farm, detach_namespace

logger = structlog.get_logger("nixkube.nri.mount")

# setns(2) namespace flag
CLONE_NEWNS = 0x00020000

# openat/open_tree dirfd sentinel
AT_FDCWD = -100

# open_tree(2) flags (Linux 5.2, include/uapi/linux/mount.h)
OPEN_TREE_CLONE = 1  # clone the subtree into a detached mount namespace
OPEN_TREE_CLOEXEC = os.O_CLOEXEC
AT_RECURSIVE = 0x8000  # recurse into sub-mounts within the subtree

# move_mount(2) flags (Linux 5.2, include/uapi/linux/mount.h)
MOVE_MOUNT_F_EMPTY_PATH = 0x4  # from_dirfd is the mount fd; from_pathname ignored
MOVE_MOUNT_T_EMPTY_PATH = 0x40  # to_dirfd is the destination; to_pathname ignored

# fsopen(2) flags (Linux 5.2, include/uapi/linux/mount.h)
FSOPEN_CLOEXEC = 0x1

# fsconfig(2) commands (Linux 5.2, include/uapi/linux/mount.h)
FSCONFIG_SET_STRING = 1  # set a string-valued parameter
FSCONFIG_CMD_CREATE = 6  # create the superblock (no key/value)

# fsmount(2) flags (Linux 5.2, include/uapi/linux/mount.h)
FSMOUNT_CLOEXEC = 0x1

# Linux syscall numbers for the new mount API.
# All introduced in Linux 5.2 via the common syscall table
# (include/uapi/asm-generic/unistd.h), so x86_64 and aarch64 share them.
_NR_OPEN_TREE = 428
_NR_MOVE_MOUNT = 429
_NR_FSOPEN = 430
_NR_FSCONFIG = 431
_NR_FSMOUNT = 432


@cache
def kernel_supports_ro() -> bool:
    """Test if kernel supports RO mounts (open_tree/move_mount). Result is cached."""
    libc = ctypes.CDLL(None, use_errno=True)
    test_path = Path("/tmp") if Path("/tmp").exists() else Path("/nix")
    try:
        fd = _open_tree(libc, test_path)
        os.close(fd)
        return True
    except OSError as e:
        if e.errno == errno.ENOSYS:
            logger.error("kernel_no_open_tree", requires="linux_5.2")
        else:
            logger.error("open_tree_test_failed", exc_info=e)
        return False


@cache
def kernel_supports_rw() -> bool:
    """Test if kernel supports new mount API for overlayfs (fsopen/fsconfig/fsmount). Result is cached.

    Probed on the filesystem of the real upper directories, not in /tmp,
    and not in NRI_CONTAINERS, whose sweep would take the probe for a
    stale volume. The container's
    /tmp is on its own rootfs, an overlay, and the kernel refuses an
    overlay upper on one: under CRI-O this said "unsupported" with
    fsconfig('upperdir') EINVAL, on a kernel whose volumes mount read-write
    fine. Measured on 2026-09-29.
    """
    import tempfile

    libc = ctypes.CDLL(None, use_errno=True)
    try:
        CSI_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=CSI_ROOT) as tmpdir:
            tmppath = Path(tmpdir)
            lowerdir = tmppath / "lower"
            upperdir = tmppath / "upper"
            workdir = tmppath / "work"

            lowerdir.mkdir()
            upperdir.mkdir()
            workdir.mkdir()

            try:
                overlay_fd = _make_overlay_fd(libc, lowerdir, upperdir, workdir)
                os.close(overlay_fd)
                return True
            except OSError as e:
                if e.errno == errno.ENOSYS:
                    logger.debug("kernel_no_overlay_mount_api", requires="linux_6.5")
                else:
                    logger.debug("overlay_mount_api_test_failed", exc_info=e)
                return False
    except Exception:
        logger.debug("overlay_mount_api_test_unexpected", exc_info=True)
        return False


def _open_tree(libc: ctypes.CDLL, path: Path) -> int:
    """Clone the mount subtree at path; return an fd to the detached clone."""
    flags = OPEN_TREE_CLONE | AT_RECURSIVE | OPEN_TREE_CLOEXEC
    fd = libc.syscall(
        ctypes.c_long(_NR_OPEN_TREE),
        ctypes.c_int(AT_FDCWD),
        ctypes.c_char_p(os.fsencode(path)),
        ctypes.c_uint(flags),
    )
    if fd < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"open_tree({path!r}): {os.strerror(errno)}")
    return int(fd)


def _move_mount(libc: ctypes.CDLL, from_fd: int, to_path: Path) -> None:
    """Attach the detached mount fd at to_path (resolved in current root)."""
    ret = libc.syscall(
        ctypes.c_long(_NR_MOVE_MOUNT),
        ctypes.c_int(from_fd),
        ctypes.c_char_p(b""),
        ctypes.c_int(AT_FDCWD),
        ctypes.c_char_p(os.fsencode(to_path)),
        ctypes.c_uint(MOVE_MOUNT_F_EMPTY_PATH),
    )
    if ret < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"move_mount(fd={from_fd} → {to_path!r}): {os.strerror(errno)}")


def open_beneath(root: Path, destination: Path) -> int:
    """An `O_PATH` fd of the directory *destination* under *root*, made where missing.

    The destination may lie on a volume the pod writes, and this runs as root: each component is opened
    with `O_NOFOLLOW`, so a link the pod placed there refuses the attach instead of redirecting it."""
    directory = os.open(root, os.O_PATH | os.O_DIRECTORY)
    try:
        for part in destination.relative_to("/").parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o755, dir_fd=directory)
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def open_file_beneath(root: Path, destination: Path) -> int:
    """An `O_PATH` fd of the file *destination* under *root*, made empty where missing; `open_beneath` for its
    directory. A link in its place refuses it."""
    directory = open_beneath(root, destination.parent)
    try:
        with contextlib.suppress(FileExistsError):
            os.close(os.open(destination.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=directory))
        # `O_PATH | O_NOFOLLOW` opens a link itself rather than failing: the mode check refuses it.
        target = os.open(destination.name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(target).st_mode):
        os.close(target)
        raise OSError(errno.EINVAL, f"{destination} is no regular file to bind a file over")
    return target


def _attach_file_beneath(libc: ctypes.CDLL, from_fd: int, destination: Path) -> None:
    """Attach the detached file mount *from_fd* at *destination*, under the current root (`open_file_beneath`)."""
    target = open_file_beneath(Path("/"), destination)
    try:
        _move_mount_to_fd(libc, from_fd, target, destination)
    finally:
        os.close(target)


def _move_mount_to_fd(libc: ctypes.CDLL, from_fd: int, to_fd: int, destination: Path) -> None:
    ret = libc.syscall(
        ctypes.c_long(_NR_MOVE_MOUNT),
        ctypes.c_int(from_fd),
        ctypes.c_char_p(b""),
        ctypes.c_int(to_fd),
        ctypes.c_char_p(b""),
        ctypes.c_uint(MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH),
    )
    if ret < 0:
        err = ctypes.get_errno()
        raise OSError(err, f"move_mount(fd={from_fd} → {destination}): {os.strerror(err)}")


def _attach_beneath(libc: ctypes.CDLL, from_fd: int, destination: Path) -> None:
    """Attach *from_fd* at *destination*, under the current root (`open_beneath`)."""
    directory = open_beneath(Path("/"), destination)
    try:
        _move_mount_to_fd(libc, from_fd, directory, destination)
    finally:
        os.close(directory)


def _make_overlay_fd(libc: ctypes.CDLL, lowerdir: Path, upperdir: Path, workdir: Path) -> int:
    """Build a detached RW overlayfs mount fd via fsopen/fsconfig/fsmount.

    Paths are resolved in the caller's namespace (daemonset), so this must be
    called before setns. The returned fd can be passed to move_mount after setns.
    The internal fsopen context fd is always closed before returning.
    """
    ctx_fd = int(
        libc.syscall(
            ctypes.c_long(_NR_FSOPEN),
            ctypes.c_char_p(b"overlay"),
            ctypes.c_uint(FSOPEN_CLOEXEC),
        )
    )
    if ctx_fd < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"fsopen(overlay): {os.strerror(errno)}")

    try:
        for key, path in (
            ("lowerdir", lowerdir),
            ("upperdir", upperdir),
            ("workdir", workdir),
        ):
            ret = libc.syscall(
                ctypes.c_long(_NR_FSCONFIG),
                ctypes.c_int(ctx_fd),
                ctypes.c_uint(FSCONFIG_SET_STRING),
                ctypes.c_char_p(key.encode()),
                ctypes.c_char_p(os.fsencode(path)),
                ctypes.c_int(0),
            )
            if ret < 0:
                errno = ctypes.get_errno()
                raise OSError(errno, f"fsconfig({key!r}={path!r}): {os.strerror(errno)}")

        ret = libc.syscall(
            ctypes.c_long(_NR_FSCONFIG),
            ctypes.c_int(ctx_fd),
            ctypes.c_uint(FSCONFIG_CMD_CREATE),
            ctypes.c_char_p(None),
            ctypes.c_char_p(None),
            ctypes.c_int(0),
        )
        if ret < 0:
            errno = ctypes.get_errno()
            raise OSError(errno, f"fsconfig(CMD_CREATE): {os.strerror(errno)}")

        mnt_fd = int(
            libc.syscall(
                ctypes.c_long(_NR_FSMOUNT),
                ctypes.c_int(ctx_fd),
                ctypes.c_uint(FSMOUNT_CLOEXEC),
                ctypes.c_uint(0),  # attr_flags: 0 = read-write
            )
        )
        if mnt_fd < 0:
            errno = ctypes.get_errno()
            raise OSError(errno, f"fsmount: {os.strerror(errno)}")

        return mnt_fd
    finally:
        os.close(ctx_fd)


class _OciRoot(TypedDict):
    path: str


class OciConfig(TypedDict):
    """The part of an OCI runtime `config.json` that rootfs_of reads."""

    root: _OciRoot


def rootfs_of(bundle: str, config: OciConfig) -> str:
    """The container's rootfs, from its bundle's OCI `config.json`.

    The spec lets `root.path` be absolute or relative to the bundle.
    containerd writes "rootfs"; CRI-O writes an absolute path into
    containers-storage, and its bundle has no rootfs directory at all.
    """
    path = config["root"]["path"]
    return path if path.startswith("/") else f"{bundle}/{path}"


def _mount_worker(
    container_pid: int,
    rootfs: str,
    nix_tree_path: Path,
    store_mounts: list[tuple[Path, Path]],
    nix_rw: bool,
    result_queue: multiprocessing.Queue[Exception | None],
    host_proc_path: str,
    farm_paths: list[Path] | None = None,
    image: Path | None = None,
    also: list[tuple[Path, list[Path], Path]] | None = None,
    files: list[tuple[Path, Path]] | None = None,
    init: rootinit.Plan | None = None,
) -> None:
    """Mount /nix and the store paths, in a process forked from the forkserver (`workers.py`).

    Sends None on success or the Exception (with traceback in __notes__) on failure.
    All arguments are passed explicitly: the forkserver has none of the daemon's state.
    """
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.syscall.restype = ctypes.c_long

        # A read-write /nix in a user namespace of its own: without this every
        # file shows as nobody's, and the container's root writes nothing.
        # Issue #1218.
        userns = user_namespace_of(host_proc_path, container_pid) if nix_rw else None

        # Step 0: Build the farm, if this container gets one.
        #
        # Here and not in the daemon, because `fs.mount-max` is 100,000 per
        # mount namespace: at 2443 mounts per closure the daemon's own
        # namespace would hold about 40 containers. This process unshares
        # first, so the mounts belong to something that is about to exit.
        if farm_paths:
            detach_namespace()
            if userns is not None:
                # The farm's writable part is the volume's own tree, so it
                # becomes the container's root's. The bound store paths stay
                # the node's: they are never written.
                (nix_tree_path / "store").mkdir(parents=True, exist_ok=True)
                own_tree(nix_tree_path, userns)
            build_farm(nix_tree_path / "store", farm_paths)
        also_fds = []
        if also and not farm_paths:
            detach_namespace()
        for tree, closure, destination in also or ():
            build_farm(tree / "store", closure)
            also_fds.append((_open_tree(libc, tree), destination))
        # Read-only single files outside /nix, from the node's store: Nix's sandbox's /bin/sh, the build's launcher.
        file_fds = []
        for source, destination in files or ():
            fd = _open_tree(libc, source)
            set_readonly_detached(fd)
            file_fds.append((fd, destination))

        # Step 1: Build the /nix mount fd while source paths are still visible.
        # Both open_tree and fsmount return fds that survive setns.
        #
        # A farm is never an overlay lower layer: overlayfs does not follow
        # submounts in one, so the container would see empty directories where
        # the store paths are. `open_tree(CLONE | AT_RECURSIVE)` carries them,
        # and the writable side of a read-write farm is the gaps between the
        # mounts, on the volume's own disk.
        #
        # composefs: the overlay over the image, in this process's own
        # namespace like the farm, and its `nix` directory cloned out. The
        # overlay holds the image's EROFS mount, as it does for CSI, so
        # both outlive this namespace through the clone.
        if image is not None:
            detach_namespace()
            volume = nix_tree_path.parent
            merged = volume / "merged"
            compose(image, merged, BASEDIR, volume, volume if nix_rw else None, userns)
            nix_fd = _open_tree(libc, merged / "nix")
        elif nix_rw and not farm_paths:
            volume = nix_tree_path.parent
            lowerdir = nix_tree_path
            if userns is not None:
                # Idmapped in this process's namespace; the overlay holds it.
                # The tree's files are hardlinks into the node's store, so a
                # chown would change the node's store.
                detach_namespace()
                lowerdir = volume / "lower-idmapped"
                bind_idmapped(nix_tree_path, lowerdir, userns)
                own_upper(volume, userns)
            nix_fd = _make_overlay_fd(
                libc,
                lowerdir=lowerdir,
                upperdir=volume / "upper",
                workdir=volume / "work",
            )
        else:
            nix_fd = _open_tree(libc, nix_tree_path)

        # Step 2: Open the container rootfs while still in the daemonset namespace.
        # /host/proc/{pid}/root reaches the container init's root; pre-pivot_root
        # that equals the host root, so appending the rootfs gives the OCI rootfs.
        rootfs_path = f"{host_proc_path}/{container_pid}/root{rootfs}"
        rootfs_fd = os.open(rootfs_path, os.O_PATH | os.O_DIRECTORY)

        # Step 3: Enter the container's mount namespace.
        with open(f"{host_proc_path}/{container_pid}/ns/mnt", "rb") as f:
            ret = libc.setns(f.fileno(), CLONE_NEWNS)
        if ret != 0:
            errno = ctypes.get_errno()
            os.close(rootfs_fd)
            raise OSError(errno, f"setns({container_pid}): {os.strerror(errno)}")

        # Step 4: Enter the container's rootfs using the fd opened before setns.
        os.fchdir(rootfs_fd)
        os.close(rootfs_fd)
        os.chroot(".")

        # Step 5: Attach /nix.
        nix_dest = Path("/nix")
        nix_dest.mkdir(exist_ok=True)
        _move_mount(libc, nix_fd, nix_dest)
        os.close(nix_fd)
        for file_fd, destination in file_fds:
            _attach_file_beneath(libc, file_fd, destination)
            os.close(file_fd)
        for tree_fd, destination in also_fds:
            _attach_beneath(libc, tree_fd, destination)
            os.close(tree_fd)

        if not nix_rw:
            # Bind clone is RW by default; flip it to RO.
            #
            # `mount_setattr(AT_RECURSIVE)` for a farm, because
            # `MS_BIND | MS_REMOUNT | MS_RDONLY` changes the top mount alone
            # and every bound store path under it would stay writable --
            # straight into /nix/store on the node, through the shared inode.
            # The farm's binds are already read-only one by one; this is what
            # covers the tree they were cloned into.
            try:
                if farm_paths:
                    set_readonly("/nix", recursive=True)
                else:
                    ret = libc.mount(None, b"/nix", None, MS_BIND | MS_REMOUNT | MS_RDONLY, None)
                    if ret != 0:
                        errno = ctypes.get_errno()
                        raise OSError(errno, f"remount /nix RO: {os.strerror(errno)}")
            except OSError:
                # Do not leave a writable /nix exposed. MNT_DETACH because a
                # farm carries submounts, and a plain umount2 over those
                # answers EBUSY.
                libc.umount2(b"/nix", MNT_DETACH)
                raise

        if init is not None:
            rootinit.apply(init)

        # Step 6: Bind-mount each store path into the container, read-only.
        # /nix is mounted now, so /nix/store/... source paths are reachable.
        # Resolve symlinks after chroot so they follow the container's view.
        #
        # Read-only: the source is a store path, on a read-only filesystem, so a
        # legitimate mount loses nothing; the source is held to the store
        # (nixidae/security#31).
        #
        # A farm's /nix/store holds one mount for each path, so its bind and the
        # read-only flag are recursive: a plain bind shows empty directories.
        for named, dst in store_mounts:
            src = named.resolve()
            if not src.is_relative_to(NIX_STORE):
                raise ValueError(
                    f"store mount source {str(named)!r} resolves to {str(src)!r} in the container, outside {NIX_STORE}"
                )
            if src.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.touch()
            ret = libc.mount(
                os.fsencode(src),
                os.fsencode(dst),
                None,
                MS_BIND | MS_REC if farm_paths else MS_BIND,
                None,
            )
            if ret != 0:
                errno = ctypes.get_errno()
                raise OSError(
                    errno,
                    f"mount(bind {src!r} → {dst!r}): {os.strerror(errno)}",
                )
            # A bind clone is read-write by default; flip it.
            try:
                if farm_paths:
                    set_readonly(dst, recursive=True)
                else:
                    ret = libc.mount(None, os.fsencode(dst), None, MS_BIND | MS_REMOUNT | MS_RDONLY, None)
                    if ret != 0:
                        errno = ctypes.get_errno()
                        raise OSError(errno, f"remount store mount {dst!r} read-only: {os.strerror(errno)}")
            except OSError:
                libc.umount2(os.fsencode(dst), MNT_DETACH)
                raise

        result_queue.put(None)
    except Exception as e:  # noqa: BLE001 -- forwarded to the parent process through the queue, traceback attached
        e.__notes__ = [traceback.format_exc()]
        result_queue.put(e)


async def mount_in_container(
    container_pid: int,
    rootfs: str,
    nix_tree_path: Path,
    store_mounts: list[tuple[Path, Path]],
    nix_rw: bool = False,
    farm_paths: list[Path] | None = None,
    image: Path | None = None,
    also: list[tuple[Path, list[Path], Path]] | None = None,
    files: list[tuple[Path, Path]] | None = None,
    init: rootinit.Plan | None = None,
) -> None:
    """Mount /nix and FHS store paths inside a container's mount namespace.

    nix_tree_path: prepared /nix tree (lowerdir for overlayfs or bind source)
    store_mounts:  additional (src, dst) pairs for bind mounts (read-write)
    nix_rw:        True → writable /nix; False → read-only
    farm_paths:    the closure to bind into `nix_tree_path/store` inside the
                   worker's own namespace. Absent means the tree is already
                   filled -- the hardlink path.
    image:         a composefs image to present instead of `nix_tree_path`.
    also:          further (tree, closure, destination) farms, read-write: another
                   container's pod store (`pod_store.SEES_PREFIX`).
    files:         (file on the node, destination) pairs, bound read-only outside /nix.
    init:          the root init to apply once /nix is attached.
    Raises the worker's original exception (with traceback) on failure.
    """
    ctx = workers.CONTEXT
    result_queue: multiprocessing.Queue[Exception | None] = ctx.Queue()

    proc = ctx.Process(
        target=_mount_worker,
        args=(
            container_pid,
            rootfs,
            nix_tree_path,
            store_mounts,
            nix_rw,
            result_queue,
            HOST_PROC_PATH,
            farm_paths,
            image,
            also,
            files,
            init,
        ),
        daemon=True,
    )
    proc.start()
    # `abandon_on_cancel`: a cancelled mount must not wait for a worker that
    # is itself stuck. The thread is left to finish against a daemon process
    # that dies with the daemon.
    await anyio.to_thread.run_sync(proc.join, abandon_on_cancel=True)  # type: ignore[call-arg]  # zuban-bug: run_sync counts defaulted parameters

    try:
        result = result_queue.get_nowait()
    except queue.Empty:
        # The worker died without answering: OOM-killed, or a segfault in
        # setns. `exitcode` is negative for a signal. Without this the
        # caller sees a bare `Empty` and nothing about the process.
        raise RuntimeError(f"mount worker for pid {container_pid} left no result (exit code {proc.exitcode})") from None
    if isinstance(result, Exception):
        logger.error("worker_spawn_failed", exc_info=result)
        raise result

    logger.info(
        "mounted_nix",
        mode="rw" if nix_rw else "ro",
        presentation="composefs" if image else "farm" if farm_paths else "hardlinks",
        store_mounts=len(store_mounts),
        pid=container_pid,
    )


def _add_worker(
    container_pid: int,
    paths: list[Path],
    result_queue: multiprocessing.Queue[Exception | None],
    host_proc_path: str,
) -> None:
    """Bind *paths* from the node's store into the running container's `/nix/store`, one read-only mount each.

    The container has started, so `/proc/<pid>/root` is its root: no rootfs from a bundle. Its `/nix/store` is
    the pod store's emptyDir, which the pod writes. Every target is opened beneath the root with `O_NOFOLLOW`,
    so a link the pod put in a name's place refuses that path instead of redirecting the mount."""
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        libc.syscall.restype = ctypes.c_long
        # Read and cloned here, where the node's store is visible: after setns only the container's is.
        sources: list[tuple[str, int | None, str]] = []
        for path in paths:
            if path.is_symlink():
                sources.append((path.name, None, os.readlink(path)))
                continue
            fd = _open_tree(libc, path)
            set_readonly_detached(fd)
            sources.append((path.name, fd, "dir" if path.is_dir() else "file"))
        root_fd = os.open(f"{host_proc_path}/{container_pid}/root", os.O_PATH | os.O_DIRECTORY)
        with open(f"{host_proc_path}/{container_pid}/ns/mnt", "rb") as namespace:
            if libc.setns(namespace.fileno(), CLONE_NEWNS) != 0:
                err = ctypes.get_errno()
                raise OSError(err, f"setns({container_pid}): {os.strerror(err)}")
        os.fchdir(root_fd)
        os.close(root_fd)
        os.chroot(".")
        store = Path("/nix/store")
        store_fd = open_beneath(Path("/"), store)
        try:
            for name, clone, what in sources:
                if clone is None:
                    with contextlib.suppress(FileExistsError):
                        os.symlink(what, name, dir_fd=store_fd)
                    continue
                if what == "dir":
                    _attach_beneath(libc, clone, store / name)
                else:
                    _attach_file_beneath(libc, clone, store / name)
                os.close(clone)
        finally:
            os.close(store_fd)
        result_queue.put(None)
    except Exception as e:  # noqa: BLE001 -- forwarded to the parent process through the queue, traceback attached
        e.__notes__ = [traceback.format_exc()]
        result_queue.put(e)


async def add_to_running_container(container_pid: int, paths: list[Path]) -> None:
    """Bind *paths* into a running container's `/nix/store` (`_add_worker`). A path already there is the
    caller's to leave out: a second mount over a name would hide the first, and a guest that read the first
    then sees a stale handle."""
    ctx = workers.CONTEXT
    result_queue: multiprocessing.Queue[Exception | None] = ctx.Queue()
    proc = ctx.Process(target=_add_worker, args=(container_pid, paths, result_queue, HOST_PROC_PATH), daemon=True)
    proc.start()
    await anyio.to_thread.run_sync(proc.join, abandon_on_cancel=True)  # type: ignore[call-arg]  # zuban-bug: run_sync counts defaulted parameters
    try:
        result = result_queue.get_nowait()
    except queue.Empty:
        raise RuntimeError(f"add worker for pid {container_pid} left no result (exit code {proc.exitcode})") from None
    if isinstance(result, Exception):
        raise result
    logger.info("added_to_running_container", pid=container_pid, paths=len(paths))
