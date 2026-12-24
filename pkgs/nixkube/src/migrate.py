# SPDX-License-Identifier: Apache-2.0

"""Move a node's state from the names of nix-csi, the project's old name, to nixkube's.

- ``/nix/var/nix-csi`` is ``/nix/var/nixkube``
- ``/nix/var/nix/gcroots/nix-csi`` is ``/nix/var/nix/gcroots/nixkube``

**Delete this module** when every node has started once with it, and no node has a store at :data:`OLD_STORE` to
retire. With it go its call in ``cli.py``, its three names in ``retire.py`` and their test, ``tests/test_migrate.py``,
the guest phase ``nix/uml/phases/migrate.py`` with its entry in ``nix/uml/default.nix``, and the job
``test-qemu-migrate-hoststore`` in ``ci/workflows/tests.nix``.

Pods run while it works, and their mounts come from these directories. A rename is safe for them: a mount holds
the directory and not its name. Their garbage collection roots are the danger. The root of a CSI volume is a link
in ``gcroots``, which moves with its directory. The root of an NRI container is indirect: a link in
``gcroots/auto`` names ``containers/<id>/build``, and that names the store path. Nix and pynixd both unlink an
``auto`` link whose target is gone, and then delete the path under the running container.

So each ``auto`` link gets a second one with the new name before anything moves. The rename of a directory makes
the old link dangle and the new one good in one step, and at every moment one of the two holds.

The collector would also unlink the new link while it still dangles. ``gc.lock`` keeps it away: Nix (``gc.cc``,
``collectGarbage``) and pynixd (``engine.py``, ``_collect``) hold it exclusive from before they read the roots
until the last delete, and this holds it shared. Shared does not stop a build, which takes it shared too. A crash
gives the lock back, and leaves each directory with either its old name and link or its new ones.

What only lists the roots, such as ``nix-store --gc --print-roots``, takes no lock and unlinks what dangles as
well. It deletes no path, but it can take the new link before the rename. So each root gets a third link after the
move, under a name that no listing has read, and this one never dangles.

The old directories go last, so their presence means that there is work left. An error is raised and ends the
process: the node pod then does not serve with half of its state.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import structlog

from .constants import CSI_GCROOTS, CSI_ROOT, NIX_ROOT
from .mountinfo import SELF, MountTable

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = structlog.get_logger("nixkube.migrate")


@dataclass(frozen=True, slots=True)
class Names:
    state: Path
    gcroots: Path


OLD: Final = Names(state=NIX_ROOT / "nix/var/nix-csi", gcroots=NIX_ROOT / "nix/var/nix/gcroots/nix-csi")
NEW: Final = Names(state=CSI_ROOT, gcroots=CSI_GCROOTS)

OLD_STORE: Final = Path("/var/lib/nix-csi")
"""The old default of ``nixkube.hostMountPath``, which a host-store node may still have to retire."""

VOLUMES: Final = "volumes"
CONTAINERS: Final = "containers"
POD_STORES: Final = "pod-stores"
TRASH: Final = ".trash"


class MigrationError(RuntimeError):
    pass


def _renamed(path: str, old: Names, new: Names) -> str | None:
    """*path* under its new name, or `None` when it is not under an old one."""
    for before, after in ((str(old.state), str(new.state)), (str(old.gcroots), str(new.gcroots))):
        if path == before or path.startswith(before + "/"):
            return after + path[len(before) :]
    return None


def state_names(path: str) -> list[str]:
    """Where the state directory that a mount names as *path* can be now.

    The kernel keeps an overlay's ``lowerdir`` as the mount was given it. So a mount from before the move names
    the old directory for as long as it lives."""
    renamed = _renamed(path, OLD, NEW)
    return [path] if renamed is None else [path, renamed]


@contextlib.contextmanager
def _no_collection(nix_state: Path) -> Iterator[None]:
    """Hold the store's ``gc.lock`` shared. Waits for a collection that runs."""
    fd = os.open(nix_state / "gc.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            logger.info("migrate_waiting_for_gc")
            fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _entries(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except FileNotFoundError:
        return []


def _old_links(auto: Path, old: Names, new: Names) -> list[tuple[Path, str]]:
    """Each indirect root that names an old directory, and its target under the new name."""
    found = []
    for link in _entries(auto):
        if link.is_symlink() and (target := _renamed(str(link.readlink()), old, new)) is not None:
            found.append((link, target))
    return found


def _discard(path: Path) -> None:
    """Delete what the new directory replaces. Never through a mount, which would empty what is mounted."""
    held = [point for point in MountTable.read(SELF).points if point == str(path) or point.startswith(f"{path}/")]
    if held:
        raise MigrationError(f"{path} is in the way, and {held[0]} is a mount")
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _merge(source: Path, target: Path) -> None:
    """Move a directory of volumes or roots into one that exists.

    Both exist when nixkube went back to an old version after a move, and wrote the old names again. The same
    volume in both: the old name's is the later one, so the other is what a publish that died left. It gets a name
    that no volume has, and the sweep deletes it once nothing mounts from it."""
    for entry in _entries(source):
        place = target / entry.name
        if entry.name == TRASH:
            _discard(entry)
            continue
        if os.path.lexists(place):
            if source.name == CONTAINERS:
                raise MigrationError(f"{entry} and {place} are both there: one container has one directory")
            place.rename(target / f"{entry.name}.{uuid.uuid4().hex}")
        entry.rename(place)
    source.rmdir()


def _move_state(old: Path, new: Path) -> None:
    new.mkdir(parents=True, exist_ok=True)
    for source in _entries(old):
        target = new / source.name
        if not os.path.lexists(target):
            source.rename(target)
        elif source.name in (VOLUMES, CONTAINERS, POD_STORES):
            _merge(source, target)
        else:
            # The daemon's socket, which the server makes again, and root's caches.
            _discard(source)


def migrate() -> bool:
    """Move this node's state, and answer whether there was any to move. Blocking. Before anything else uses it."""
    return move(OLD, NEW, NIX_ROOT / "nix/var/nix")


def move(old: Names, new: Names, nix_state: Path) -> bool:
    if not os.path.lexists(old.state) and not os.path.lexists(old.gcroots):
        return False
    auto = nix_state / "gcroots" / "auto"
    logger.info("migrate_started", state=str(old.state), gcroots=str(old.gcroots))
    with _no_collection(nix_state):
        links = _old_links(auto, old, new)
        for link, target in links:
            # A run that died made some of them.
            with contextlib.suppress(FileExistsError):
                (auto / f"nixkube-{link.name}").symlink_to(target)

        _move_state(old.state, new.state)
        if not os.path.lexists(new.gcroots):
            with contextlib.suppress(FileNotFoundError):
                old.gcroots.rename(new.gcroots)
        elif os.path.lexists(old.gcroots):
            _merge(old.gcroots, new.gcroots)

        for link, target in links:
            with contextlib.suppress(FileExistsError):
                (auto / f"nixkube-moved-{link.name}").symlink_to(target)
        for link, _ in links:
            # A listing of the roots can be first.
            (auto / f"nixkube-{link.name}").unlink(missing_ok=True)
            link.unlink(missing_ok=True)
        with contextlib.suppress(FileNotFoundError):
            old.state.rmdir()
    logger.info("migrate_done", roots=len(links))
    return True
