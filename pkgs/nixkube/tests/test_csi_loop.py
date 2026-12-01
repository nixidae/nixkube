# SPDX-License-Identifier: Apache-2.0

import ctypes
import errno
import fcntl
import os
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
    return fake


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
