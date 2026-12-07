# SPDX-License-Identifier: Apache-2.0
"""Root init: the files and directories a scratch container wants in its root filesystem (RFC-009 Proposal 7).

A StorePaths resource holds a system's init in `spec.init.<system>`, in the shape dinix-init's spec has: `mustExist`,
`dirs`, `copies` and `links`. The mount worker applies it after it attaches /nix, as the node's root, before
pivot_root: the root filesystem is still writable then, under `readOnlyRootFilesystem` too.

The steps run in a fixed order: every mustExist, the dirs with parents first, the copies, the links.

- Ownership. Each id in the resource is the container's, and goes through the container's full uid and gid maps.
  With `hostUsers: false` a file the node's root makes is nobody's inside the container; an id the maps do not hold
  is refused. A directory NRI makes without an owner, and each parent NRI makes, is the container's root's.
- Rootfs only. A dir, a copy or a link acts on the root filesystem's own mount. This runs as the node's root, so on a
  volume, which another pod can share, a chown would reach a directory that is not this container's. A dir on a
  volume passes only when it already is what the step asks. mustExist reads anywhere.
- No link is followed while a path is resolved: the image could otherwise point a step anywhere on the node.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import errno
import os
import re
import secrets
import stat
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, Final

from ..store import STORE_PATH_RE

_NR_OPENAT2: Final = 437  # the common syscall table: x86_64 and aarch64 share it
RESOLVE_NO_XDEV: Final = 0x01
RESOLVE_NO_MAGICLINKS: Final = 0x02
RESOLVE_NO_SYMLINKS: Final = 0x04
RESOLVE_BENEATH: Final = 0x08
RESOLVE_IN_ROOT: Final = 0x10

_MODE_RE: Final = re.compile(r"[0-7]{3,4}")
_ID_MAX: Final = 2**32 - 2  # (uid_t) -1 means "unchanged" to chown
_TEMP_PREFIX: Final = ".nixkube-init-"
PASSWD: Final = PurePosixPath("/etc/passwd")

_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_libc.syscall.restype = ctypes.c_long


class InitRefused(ValueError):
    """The init cannot be applied to this container. The message reaches the pod."""


class Kind(StrEnum):
    ANY = "any"
    DIR = "dir"
    FILE = "file"


@dataclasses.dataclass(frozen=True, slots=True)
class Dir:
    path: PurePosixPath
    mode: int
    uid: int | None
    gid: int | None


@dataclasses.dataclass(frozen=True, slots=True)
class Copy:
    path: PurePosixPath
    source: str
    mode: int
    uid: int
    gid: int


@dataclasses.dataclass(frozen=True, slots=True)
class Init:
    """One system's init, as the resource holds it: ids are the container's."""

    must_exist: tuple[tuple[PurePosixPath, Kind], ...] = ()
    dirs: tuple[Dir, ...] = ()
    copies: tuple[Copy, ...] = ()
    links: tuple[tuple[PurePosixPath, str], ...] = ()

    def store_paths(self) -> set[Path]:
        """What the container's store needs for this init: each copy's source, and each link's target in the store."""
        found = {Path(match.group()) for c in self.copies if (match := STORE_PATH_RE.match(c.source))}
        return found | {Path(match.group()) for _, target in self.links if (match := STORE_PATH_RE.match(target))}


def _path(text: object, where: str) -> PurePosixPath:
    if not isinstance(text, str) or not text.startswith("/") or text == "/":
        raise InitRefused(f"{where}: {text!r} is not an absolute path below /")
    path = PurePosixPath(text)
    if str(path) != text or ".." in path.parts or "." in path.parts:
        raise InitRefused(f"{where}: {text!r} is not a normal path: no '.', '..', '//' or trailing '/'")
    return path


def _mode(value: object, where: str) -> int:
    if not isinstance(value, str) or not _MODE_RE.fullmatch(value):
        raise InitRefused(f'{where}: mode {value!r} is not an octal string such as "0755"')
    return int(value, 8)


def _id(value: object, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _ID_MAX:
        raise InitRefused(f"{where}: {value!r} is not a user or group id")
    return value


def _entries(init: Mapping[str, Any], key: str, where: str) -> Mapping[str, Any]:  # Any: JSON from the API
    entries: object = init.get(key) or {}
    if not isinstance(entries, Mapping):
        raise InitRefused(f"{where}: {key} is not a map")
    return entries


def parse_init(init: object, where: str) -> Init:
    """The init in *init*, a resource's `spec.init.<system>`. *where* names it in a refusal."""
    if not isinstance(init, Mapping):
        raise InitRefused(f"{where} is not a map")
    unknown = set(init) - {"mustExist", "dirs", "copies", "links"}
    if unknown:
        raise InitRefused(f"{where} has unknown keys: {', '.join(sorted(unknown))}")
    must_exist = []
    for text, entry in _entries(init, "mustExist", where).items():
        at = f"{where}.mustExist {text}"
        kind = entry.get("kind", Kind.ANY) if isinstance(entry, Mapping) else None
        if kind not in tuple(Kind):
            raise InitRefused(f"{at}: kind {kind!r} is not one of {', '.join(Kind)}")
        must_exist.append((_path(text, at), Kind(kind)))
    dirs = []
    for text, entry in _entries(init, "dirs", where).items():
        at = f"{where}.dirs {text}"
        if not isinstance(entry, Mapping):
            raise InitRefused(f"{at} is not a map")
        dirs.append(
            Dir(_path(text, at), _mode(entry.get("mode"), at), _id(entry.get("uid"), at), _id(entry.get("gid"), at))
        )
    copies = []
    for text, entry in _entries(init, "copies", where).items():
        at = f"{where}.copies {text}"
        if not isinstance(entry, Mapping):
            raise InitRefused(f"{at} is not a map")
        source = entry.get("source")
        if not isinstance(source, str) or not STORE_PATH_RE.match(source):
            raise InitRefused(f"{at}: source {source!r} is not a path in the store")
        copies.append(
            Copy(
                _path(text, at),
                source,
                _mode(entry.get("mode", "0644"), at),
                _id(entry.get("uid", 0), at) or 0,
                _id(entry.get("gid", 0), at) or 0,
            )
        )
    links = []
    for text, target in _entries(init, "links", where).items():
        at = f"{where}.links {text}"
        if not isinstance(target, str) or not target or "\x00" in target:
            raise InitRefused(f"{at}: target {target!r} is not a path")
        links.append((_path(text, at), target))
    made = [path for path, _ in must_exist] + [d.path for d in dirs]
    written = [c.path for c in copies] + [path for path, _ in links]
    for path in written:
        if path in made or written.count(path) > 1:
            raise InitRefused(f"{where}: {path} is named by more than one step that makes it")
    return Init(tuple(must_exist), tuple(sorted(dirs, key=_depth)), tuple(copies), tuple(links))


def _depth(step: Dir) -> tuple[int, str]:
    return len(step.path.parts), str(step.path)


@dataclasses.dataclass(frozen=True, slots=True)
class IdMap:
    """`/proc/<pid>/uid_map` or `gid_map`: (inside, outside, count) ranges."""

    ranges: tuple[tuple[int, int, int], ...]

    def to_host(self, inside: int) -> int | None:
        for first, outside, count in self.ranges:
            if first <= inside < first + count:
                return outside + inside - first
        return None


def parse_id_map(text: str) -> IdMap:
    return IdMap(
        tuple((int(a), int(b), int(c)) for a, b, c in (line.split() for line in text.splitlines() if line.strip()))
    )


@dataclasses.dataclass(frozen=True, slots=True)
class HostDir:
    path: PurePosixPath
    mode: int
    uid: int | None
    gid: int | None


@dataclasses.dataclass(frozen=True, slots=True)
class HostCopy:
    path: PurePosixPath
    content: bytes
    mode: int
    uid: int
    gid: int


@dataclasses.dataclass(frozen=True, slots=True)
class Plan:
    """An init ready for the mount worker: ids are the node's, copies carry their content."""

    root_uid: int
    root_gid: int
    must_exist: tuple[tuple[PurePosixPath, Kind], ...]
    dirs: tuple[HostDir, ...]
    copies: tuple[HostCopy, ...]
    links: tuple[tuple[PurePosixPath, str], ...]


def plan(init: Init, uids: IdMap, gids: IdMap, contents: Mapping[str, bytes]) -> Plan:
    """*init* with each id on the node's side of the maps; *contents* holds each copy's source. Every id is checked
    here, before the worker changes anything."""

    def uid(value: int) -> int:
        if (host := uids.to_host(value)) is None:
            raise InitRefused(f"uid {value} is outside the container's user namespace")
        return host

    def gid(value: int) -> int:
        if (host := gids.to_host(value)) is None:
            raise InitRefused(f"gid {value} is outside the container's user namespace")
        return host

    return Plan(
        root_uid=uid(0),
        root_gid=gid(0),
        must_exist=init.must_exist,
        dirs=tuple(
            HostDir(d.path, d.mode, None if d.uid is None else uid(d.uid), None if d.gid is None else gid(d.gid))
            for d in init.dirs
        ),
        copies=tuple(HostCopy(c.path, contents[c.source], c.mode, uid(c.uid), gid(c.gid)) for c in init.copies),
        links=init.links,
    )


def check_user(init: Init, contents: Mapping[str, bytes], uid: int) -> None:
    """Refuse a container whose uid the copied /etc/passwd does not name: `getpwuid` fails in it, and so do
    programs that ask who they are. An init that copies no /etc/passwd leaves the image's alone."""
    copy = next((c for c in init.copies if c.path == PASSWD), None)
    if copy is None:
        return
    for line in contents[copy.source].decode(errors="replace").splitlines():
        fields = line.split(":")
        if len(fields) > 2 and fields[2] == str(uid):
            return
    raise InitRefused(f"the container runs as uid {uid}, and {PASSWD} from {copy.source} has no entry for it")


class _OpenHow(ctypes.Structure):
    _fields_ = (("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64))


def openat2(directory: int, path: str, flags: int, resolve: int) -> int:
    how = _OpenHow(flags | os.O_CLOEXEC, 0, resolve)
    fd = _libc.syscall(
        ctypes.c_long(_NR_OPENAT2),
        ctypes.c_int(directory),
        ctypes.c_char_p(os.fsencode(path)),
        ctypes.byref(how),
        ctypes.c_size_t(ctypes.sizeof(how)),
    )
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), path)
    return int(fd)


# One component at a time below a directory already checked: no link, no other mount.
_STEP: Final = RESOLVE_NO_SYMLINKS | RESOLVE_NO_XDEV | RESOLVE_BENEATH


def _refusal(path: PurePosixPath, error: OSError) -> InitRefused:
    why = {
        errno.EXDEV: "is on a volume or another mount, and init changes the root filesystem alone",
        errno.ELOOP: "is reached through a link, which init does not follow",
        errno.ENOTDIR: "is reached through something that is not a directory",
        errno.EBUSY: "is a mount point",
        errno.EISDIR: "is a directory",
        errno.ENOENT: "does not exist",
    }.get(error.errno or 0, os.strerror(error.errno or 0))
    return InitRefused(f"{path} {why}")


def _set(fd: int, mode: int, uid: int | None, gid: int | None) -> None:
    """Owner first, then mode: chown clears the set-id bits. Both after the create, because the umask strips bits."""
    st = os.fstat(fd)
    if (uid is not None and st.st_uid != uid) or (gid is not None and st.st_gid != gid):
        os.fchown(fd, -1 if uid is None else uid, -1 if gid is None else gid)
        st = os.fstat(fd)
    if stat.S_IMODE(st.st_mode) != mode:
        os.fchmod(fd, mode)


def _open_dir(root: int, path: PurePosixPath, owner: tuple[int, int]) -> tuple[int, bool]:
    """A directory fd of *path* on the root's mount, each missing directory made the container root's, 0755. Also
    whether the last one was made here."""
    fd = os.dup(root)
    made = False
    try:
        for part in path.parts[1:]:
            try:
                child = openat2(fd, part, os.O_RDONLY | os.O_DIRECTORY, _STEP)
                made = False
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=fd)
                child = openat2(fd, part, os.O_RDONLY | os.O_DIRECTORY, _STEP)
                _set(child, 0o755, *owner)
                made = True
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd, made


def _must_exist(root: int, path: PurePosixPath, kind: Kind) -> None:
    try:
        fd = openat2(root, str(path), os.O_PATH, RESOLVE_IN_ROOT | RESOLVE_NO_MAGICLINKS)
    except OSError as error:
        raise _refusal(path, error) from error
    try:
        mode = os.fstat(fd).st_mode
    finally:
        os.close(fd)
    if (kind is Kind.DIR and not stat.S_ISDIR(mode)) or (kind is Kind.FILE and not stat.S_ISREG(mode)):
        raise InitRefused(f"{path} must be a {kind}, and is not")


def _dir(root: int, step: HostDir, owner: tuple[int, int]) -> None:
    try:
        fd, made = _open_dir(root, step.path, owner)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise _refusal(step.path, error) from error
        _dir_elsewhere(root, step, error)
        return
    try:
        if made:
            _set(
                fd,
                step.mode,
                step.uid if step.uid is not None else owner[0],
                step.gid if step.gid is not None else owner[1],
            )
        else:
            _set(fd, step.mode, step.uid, step.gid)
    finally:
        os.close(fd)


def _dir_elsewhere(root: int, step: HostDir, crossing: OSError) -> None:
    """A dir on a volume passes when it is already what the step asks; any change there is refused."""
    try:
        fd = openat2(root, str(step.path), os.O_PATH | os.O_DIRECTORY, RESOLVE_IN_ROOT | RESOLVE_NO_SYMLINKS)
    except OSError as error:
        raise _refusal(step.path, crossing) from error
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if (
        stat.S_IMODE(st.st_mode) != step.mode
        or (step.uid is not None and st.st_uid != step.uid)
        or (step.gid is not None and st.st_gid != step.gid)
    ):
        raise _refusal(step.path, crossing)


def _copy(root: int, step: HostCopy, owner: tuple[int, int]) -> None:
    """Write a new file beside the target and rename it over: the target, whatever it is, is replaced and never
    written through."""
    try:
        parent, _ = _open_dir(root, step.path.parent, owner)
    except OSError as error:
        raise _refusal(step.path.parent, error) from error
    temp = _TEMP_PREFIX + secrets.token_hex(8)
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=parent)
        try:
            view = memoryview(step.content)
            while view:
                view = view[os.write(fd, view) :]
            _set(fd, step.mode, step.uid, step.gid)
        finally:
            os.close(fd)
        try:
            os.rename(temp, step.path.name, src_dir_fd=parent, dst_dir_fd=parent)
        except OSError as error:
            os.unlink(temp, dir_fd=parent)
            raise _refusal(step.path, error) from error
    finally:
        os.close(parent)


def _link(root: int, path: PurePosixPath, target: str, owner: tuple[int, int]) -> None:
    """A link that is there with the same target passes; anything else in its place is refused. The link is the
    container root's: in a sticky directory such as /tmp, `fs.protected_symlinks` follows a link only for its owner
    or the directory's."""
    try:
        parent, _ = _open_dir(root, path.parent, owner)
    except OSError as error:
        raise _refusal(path.parent, error) from error
    try:
        try:
            os.symlink(target, path.name, dir_fd=parent)
        except FileExistsError:
            try:
                there = os.readlink(path.name, dir_fd=parent)
            except OSError as error:
                raise InitRefused(f"{path} is there and is not a link") from error
            if there != target:
                raise InitRefused(f"{path} is there and links to {there}, not {target}") from None
            return
        os.chown(path.name, *owner, dir_fd=parent, follow_symlinks=False)
    finally:
        os.close(parent)


def apply(plan: Plan, root: Path = Path("/")) -> None:
    """Run *plan* against the filesystem at *root*: the container's, once the worker has chrooted into it."""
    owner = (plan.root_uid, plan.root_gid)
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for path, kind in plan.must_exist:
            _must_exist(root_fd, path, kind)
        for step in plan.dirs:
            _dir(root_fd, step, owner)
        for copy in plan.copies:
            _copy(root_fd, copy, owner)
        for path, target in plan.links:
            _link(root_fd, path, target, owner)
    finally:
        os.close(root_fd)
