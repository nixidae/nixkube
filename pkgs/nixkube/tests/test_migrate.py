# SPDX-License-Identifier: Apache-2.0

"""The move of a node's state off the old names, stopped at every step.

`collect` is the root walk of Nix's collector (`gc.cc`, `findRoots`) on a tree of links: what it roots, and the
`gcroots/auto` links it unlinks because their target is gone. The guest phase `nix/uml/phases/migrate.py` asks the
real one.
"""

from __future__ import annotations

import fcntl
import os
import shutil
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src import migrate as module
from src.migrate import NEW, OLD, MigrationError, Names, move, state_names

if TYPE_CHECKING:
    from collections.abc import Callable

STORE = "/nix/store/"
CSI = f"{STORE}aaa-csi"
NRI = f"{STORE}bbb-nri"
IMAGE = f"{STORE}ccc-nri-image"
REQUESTED = f"{STORE}ddd-requested"
OTHER = f"{STORE}eee-of-the-host"
LATER = f"{STORE}fff-nri-after-the-rollback"
IN_USE = {CSI, NRI, IMAGE, REQUESTED, OTHER, LATER}


class Node:
    """A node's /nix/var under *root*, as a nixkube that wrote *names* left it."""

    def __init__(self, root: Path) -> None:
        self.nix = root / "nix/var/nix"
        self.auto = self.nix / "gcroots/auto"
        self.auto.mkdir(parents=True)
        self.old = Names(state=root / "nix/var/nix-csi", gcroots=self.nix / "gcroots/nix-csi")
        self.new = Names(state=root / "nix/var/nixkube", gcroots=self.nix / "gcroots/nixkube")
        self.links = 0
        self.add_root(root / "home/result", OTHER)

    def add_root(self, link: Path, target: str) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(target)
        (self.auto / f"hash{self.links}").symlink_to(link)
        self.links += 1

    def add_volume(self, names: Names, volume: str, target: str) -> None:
        (names.state / "volumes" / volume / "nix").mkdir(parents=True)
        (names.state / "volumes" / volume / "target").write_text(target)
        self.add_root(names.gcroots / volume / "build", target)

    def add_container(self, names: Names, container: str, *targets: str) -> None:
        for index, target in enumerate(targets):
            self.add_root(names.state / "containers" / container / f"build-{index}", target)

    def fill(self, names: Names) -> None:
        self.add_volume(names, "csi-1", CSI)
        self.add_container(names, "c1", NRI, IMAGE)
        self.add_root(names.state / "containers/c1/requested/ddd-requested", REQUESTED)
        (names.state / "containers/.trash").mkdir()
        (names.state / "daemon-socket").mkdir()
        (names.state / "daemon-socket/socket").touch()
        (names.state / "root/.cache").mkdir(parents=True)
        # NRI's own sockets, under the new name in every version.
        self.new.state.mkdir(exist_ok=True)
        (self.new.state / "wait-req.sock").touch()

    def migrate(self) -> bool:
        return move(self.old, self.new, self.nix)

    def collect(self, *, prune: bool) -> set[str]:
        roots: set[str] = set()
        for directory, names, files in os.walk(self.nix / "gcroots"):
            for name in names + files:
                link = Path(directory, name)
                if not link.is_symlink():
                    continue
                target = link.readlink()
                if str(target).startswith(STORE):
                    roots.add(str(target))
                elif not os.path.lexists(target):
                    if prune and Path(directory) == self.auto:
                        link.unlink()
                elif target.is_symlink() and str(target.readlink()).startswith(STORE):
                    roots.add(str(target.readlink()))
        return roots

    def collector_is_locked_out(self) -> bool:
        with (self.nix / "gc.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False

    def names_left(self) -> list[str]:
        """Everything that still says the old name: a path, or a link's target."""
        return [
            str(path)
            for path in self.nix.parent.rglob("*")
            if "nix-csi" in str(path) or (path.is_symlink() and "nix-csi" in str(path.readlink()))
        ]


@pytest.fixture
def node(tmp_path: Path) -> Node:
    return Node(tmp_path)


class Killed(BaseException):
    """The process ends here. Not an `Exception`, so no handler takes it."""


def before_each_change(monkeypatch: pytest.MonkeyPatch, step: Callable[[], None]) -> None:
    """Call *step* before each change `migrate` makes to the disk."""

    def stepped(function: Callable[..., Any]) -> Callable[..., Any]:  # Any: each patched function keeps its own
        def call(*args: Any, **kwargs: Any) -> Any:
            step()
            return function(*args, **kwargs)

        return call

    for name in ("rename", "symlink_to", "unlink", "rmdir", "mkdir"):
        monkeypatch.setattr(Path, name, stepped(getattr(Path, name)))
    monkeypatch.setattr(shutil, "rmtree", stepped(shutil.rmtree))


def changes_of_a_whole_run(root: Path, setup: Callable[[Node], None]) -> int:
    node = Node(root)
    setup(node)
    count = 0

    def step() -> None:
        nonlocal count
        count += 1

    with pytest.MonkeyPatch.context() as patch:
        before_each_change(patch, step)
        node.migrate()
    return count


def first_move(node: Node) -> None:
    node.fill(node.old)
    node.add_container(node.old, "c2", LATER)


def after_a_rollback(node: Node) -> None:
    """The new version ran, then the old one, which wrote its names again beside the new."""
    node.fill(node.new)
    node.add_volume(node.old, "csi-2", CSI)
    # A publish that the new version did not finish, and the old one did.
    (node.new.state / "volumes/csi-2/nix").mkdir(parents=True)
    (node.new.gcroots / "csi-2").mkdir()
    node.add_container(node.old, "c2", LATER)
    (node.old.state / "containers/.trash").mkdir()
    (node.old.state / "daemon-socket").mkdir()
    (node.old.state / "root/.cache").mkdir(parents=True)


SETUPS = pytest.mark.parametrize("setup", [first_move, after_a_rollback])


@SETUPS
def test_everything_moves_and_stays_rooted(node: Node, setup: Callable[[Node], None]) -> None:
    setup(node)
    assert node.migrate()
    assert node.collect(prune=True) == IN_USE
    assert node.names_left() == []
    assert (node.new.state / "volumes/csi-1/target").read_text() == CSI
    assert (node.new.state / "containers/c1/build-0").is_symlink()
    assert (node.new.state / "daemon-socket").is_dir()
    assert (node.new.state / "wait-req.sock").exists()


@SETUPS
def test_a_second_run_changes_nothing(
    node: Node, setup: Callable[[Node], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    setup(node)
    node.migrate()

    def step() -> None:
        pytest.fail("a second run changed the disk")

    before_each_change(monkeypatch, step)
    assert not node.migrate()


def test_a_fresh_node_gets_no_file_and_no_lock(node: Node) -> None:
    assert not node.migrate()
    assert not (node.nix / "gc.lock").exists()
    assert not node.new.state.exists()


@SETUPS
def test_a_run_that_dies_at_any_step_leaves_every_path_rooted(tmp_path: Path, setup: Callable[[Node], None]) -> None:
    """Killed before each change in turn. The lock is gone with the process, so a collector runs then, and it
    unlinks what dangles. The next run finishes, or dies one step later and so on."""
    steps = changes_of_a_whole_run(tmp_path / "count", setup)
    assert steps > 10
    for last in range(steps):
        node = Node(tmp_path / str(last))
        setup(node)
        left = last

        def step(node: Node = node) -> None:
            nonlocal left
            assert node.collect(prune=False) == IN_USE, "a path lost its root while the move ran"
            assert node.collector_is_locked_out(), "the collector can run while the move does"
            if left == 0:
                raise Killed
            left -= 1

        with pytest.MonkeyPatch.context() as patch, pytest.raises(Killed):
            before_each_change(patch, step)
            node.migrate()
        assert node.collect(prune=True) == IN_USE, f"a collector after a death at step {last}"
        node.migrate()
        assert node.collect(prune=True) == IN_USE, f"the run after a death at step {last}"
        assert node.names_left() == [], f"the run after a death at step {last}"


@SETUPS
def test_a_listing_of_the_roots_at_any_step_takes_none(
    node: Node, setup: Callable[[Node], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`nix-store --gc --print-roots` takes no lock, and unlinks what dangles."""
    setup(node)
    listing = False

    def step() -> None:
        nonlocal listing
        if not listing:  # Its own unlink is patched too.
            listing = True
            node.collect(prune=True)
            listing = False

    with monkeypatch.context() as patch:
        before_each_change(patch, step)
        node.migrate()
    assert node.collect(prune=True) == IN_USE
    assert node.names_left() == []


def test_the_model_collector_finds_a_missing_repair(node: Node) -> None:
    """The control: a move of the directories alone unroots what the containers run from."""
    first_move(node)
    (node.old.state / "containers").rename(node.new.state / "containers")
    assert node.collect(prune=True) == IN_USE - {NRI, IMAGE, REQUESTED, LATER}


def test_the_move_waits_for_a_collection_that_runs(node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
    node.fill(node.old)
    waiting = threading.Event()

    class Log:
        def info(self, event: str, **_: object) -> None:
            if event == "migrate_waiting_for_gc":
                waiting.set()

    monkeypatch.setattr(module, "logger", Log())
    with (node.nix / "gc.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mover = threading.Thread(target=node.migrate)
        mover.start()
        assert waiting.wait(10)
        assert (node.old.state / "containers/c1").is_dir()
        assert not list(node.auto.glob("nixkube-*"))
    mover.join(10)
    assert not mover.is_alive()
    assert node.names_left() == []


def test_a_volume_that_both_names_hold_keeps_the_later_one(node: Node) -> None:
    after_a_rollback(node)
    node.migrate()
    volumes = node.new.state / "volumes"
    assert (volumes / "csi-2/target").read_text() == CSI
    assert (node.new.gcroots / "csi-2/build").is_symlink()
    # What the other one left has a name no volume has, for the sweep.
    assert len([v for v in volumes.iterdir() if v.name.startswith("csi-2.")]) == 1


def test_a_container_that_both_names_hold_is_an_error(node: Node) -> None:
    node.add_container(node.old, "c1", NRI)
    node.add_container(node.new, "c1", IMAGE)
    with pytest.raises(MigrationError, match="c1"):
        node.migrate()
    assert node.collect(prune=True) >= {NRI, IMAGE}


def test_a_state_directory_on_another_filesystem_is_an_error(node: Node, monkeypatch: pytest.MonkeyPatch) -> None:
    first_move(node)

    def refused(self: Path, target: Path) -> Path:
        raise OSError(18, "Invalid cross-device link", str(self), None, str(target))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", refused)
        with pytest.raises(OSError, match="cross-device"):
            node.migrate()
    assert node.collect(prune=True) == IN_USE


def test_nothing_is_deleted_through_a_mount(node: Node, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    after_a_rollback(node)
    table = tmp_path / "mountinfo"
    table.write_text(f"1 0 8:1 / {node.old.state}/root/.cache rw - ext4 x rw\n")
    monkeypatch.setattr(module, "SELF", table)
    with pytest.raises(MigrationError, match="is a mount"):
        node.migrate()
    assert (node.old.state / "root/.cache").is_dir()


def test_state_names() -> None:
    assert state_names(f"{OLD.state}/volumes/v/erofs") == [
        f"{OLD.state}/volumes/v/erofs",
        f"{NEW.state}/volumes/v/erofs",
    ]
    assert state_names(f"{NEW.state}/volumes/v/erofs") == [f"{NEW.state}/volumes/v/erofs"]
    assert state_names(f"{OLD.state}-other/x") == [f"{OLD.state}-other/x"]
