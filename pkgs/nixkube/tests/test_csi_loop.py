# SPDX-License-Identifier: Apache-2.0

import ctypes
import errno
import fcntl
import os
import stat
from pathlib import Path

import pytest

from src.csi import loop


def test_the_config_has_the_kernel_layout() -> None:
    # sizeof(struct loop_config) on Linux: 4 + 4 + 232 + 64.
    assert ctypes.sizeof(loop.LoopConfig) == 304
    assert ctypes.sizeof(loop.LoopInfo64) == 232


def test_the_device_is_read_only_and_clears_itself() -> None:
    config = loop.config_for(7, b"/nix/store/x-image/image.cfs")
    assert config.fd == 7
    assert config.info.lo_flags == loop.LO_FLAGS_READ_ONLY | loop.LO_FLAGS_AUTOCLEAR
    assert bytes(config.info.lo_file_name).rstrip(b"\0") == b"/nix/store/x-image/image.cfs"


class FakeKernel:
    """`/dev/loop-control` hands out `free` in order; LOOP_CONFIGURE on a
    device in `busy` answers EBUSY, on one in `broken` answers EINVAL."""

    def __init__(self, free: list[int]) -> None:
        self.free = list(free)
        self.busy: set[int] = set()
        self.broken: set[int] = set()
        self.fds: dict[int, str] = {}
        self.closed: list[str] = []

    def open(self, path: str | Path, _flags: int) -> int:
        fd = 100 + len(self.fds)
        self.fds[fd] = str(path)
        return fd

    def close(self, fd: int) -> None:
        self.closed.append(self.fds[fd])

    def ioctl(self, fd: int, request: int, _arg: object = 0) -> int:
        if request == loop.LOOP_CTL_GET_FREE:
            return self.free.pop(0)
        number = int(self.fds[fd].removeprefix("/dev/loop"))
        if number in self.busy:
            raise OSError(errno.EBUSY, "Device or resource busy")
        if number in self.broken:
            raise OSError(errno.EINVAL, "Invalid argument")
        return 0


@pytest.fixture
def kernel(monkeypatch: pytest.MonkeyPatch) -> FakeKernel:
    fake = FakeKernel(free=[3, 4])
    monkeypatch.setattr(os, "open", fake.open)
    monkeypatch.setattr(os, "close", fake.close)
    monkeypatch.setattr(fcntl, "ioctl", fake.ioctl)
    monkeypatch.setattr(loop, "node", lambda number: f"/dev/loop{number}")
    return fake


@pytest.fixture
def made(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[tuple[str, int, int]]:
    """os.mknod recorded, not run: a test may not make a block device."""
    calls: list[tuple[str, int, int]] = []

    def mknod(path: str, mode: int, device: int) -> None:
        calls.append((path, mode, device))
        Path(path).touch()

    monkeypatch.setattr(os, "mknod", mknod)
    return calls


def sysfs(root: Path, number: int, numbers: str) -> str:
    (root / f"loop{number}").mkdir(parents=True)
    (root / f"loop{number}" / "dev").write_text(numbers + "\n")
    return str(root)


def test_a_node_the_pod_has_is_used_as_it_is(tmp_path: Path, made: list[tuple[str, int, int]]) -> None:
    (tmp_path / "loop3").touch()
    assert loop.node(3, dev=str(tmp_path), sysfs=str(tmp_path / "none")) == f"{tmp_path}/loop3"
    assert made == []


def test_a_node_made_after_the_pod_started_is_made_from_sysfs(tmp_path: Path, made: list[tuple[str, int, int]]) -> None:
    """The kernel made loop8 on the host after the pod copied /dev (nixidae#1963)."""
    dev = tmp_path / "dev"
    dev.mkdir()
    # max_part shifts the minor, so it comes from sysfs, never from 7:8.
    blocks = sysfs(tmp_path / "sys", 8, "7:128")
    assert loop.node(8, dev=str(dev), sysfs=blocks) == f"{dev}/loop8"
    [(path, mode, device)] = made
    assert path == f"{dev}/loop8"
    assert stat.S_ISBLK(mode)
    assert (os.major(device), os.minor(device)) == (7, 128)


def test_a_node_another_mount_just_made_is_fine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = tmp_path / "dev"
    dev.mkdir()

    def raced(path: str, _mode: int, _device: int) -> None:
        raise FileExistsError(path)

    monkeypatch.setattr(os, "mknod", raced)
    assert loop.node(2, dev=str(dev), sysfs=sysfs(tmp_path / "sys", 2, "7:2")) == f"{dev}/loop2"


def test_a_device_taken_first_is_skipped(kernel: FakeKernel) -> None:
    kernel.busy = {3}
    with loop.attached(Path("/nix/store/x-image/image.cfs")) as device:
        assert device == "/dev/loop4"
    # Every descriptor closes: the device then lives as long as its mount.
    assert sorted(kernel.closed) == sorted(kernel.fds.values())


def test_another_refusal_names_the_device(kernel: FakeKernel) -> None:
    kernel.broken = {3}
    with (
        pytest.raises(OSError, match=r"LOOP_CONFIGURE /dev/loop3 for /nix/store/x-image/image.cfs") as raised,
        loop.attached(Path("/nix/store/x-image/image.cfs")),
    ):
        pass
    assert raised.value.errno == errno.EINVAL
    assert sorted(kernel.closed) == sorted(kernel.fds.values())


def test_it_gives_up_when_every_device_is_taken(kernel: FakeKernel) -> None:
    kernel.free = list(range(loop.ATTEMPTS))
    kernel.busy = set(kernel.free)
    with (
        pytest.raises(OSError, match="no free loop device") as raised,
        loop.attached(Path("/nix/store/x-image/image.cfs")),
    ):
        pass
    assert raised.value.errno == errno.EBUSY
