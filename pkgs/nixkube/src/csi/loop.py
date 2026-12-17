# SPDX-License-Identifier: Apache-2.0

"""A read-only loop device over an image file, for a kernel that refuses
to mount EROFS from the file itself.

EROFS takes a file only when its mapping reads pages. A file on overlayfs
has none: `mount(2)` answers ENOTBLK. Measured on vivarium's UML nodes,
whose /nix is an overlay (kernel 7.2.9, CONFIG_EROFS_FS_BACKED_BY_FILE=y).

Standard library only, so a node without nixkube's environment can run it.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import stat
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

# linux/loop.h
LOOP_CTL_GET_FREE: Final = 0x4C82
LOOP_CONFIGURE: Final = 0x4C0A
LO_FLAGS_READ_ONLY: Final = 1
LO_FLAGS_AUTOCLEAR: Final = 4
LO_NAME_SIZE: Final = 64
LO_KEY_SIZE: Final = 32

# Another process can take the device LOOP_CTL_GET_FREE named before this
# one configures it; LOOP_CONFIGURE then answers EBUSY and the next free
# device is asked for.
ATTEMPTS: Final = 16


class LoopInfo64(ctypes.Structure):
    _fields_ = (
        ("lo_device", ctypes.c_uint64),
        ("lo_inode", ctypes.c_uint64),
        ("lo_rdevice", ctypes.c_uint64),
        ("lo_offset", ctypes.c_uint64),
        ("lo_sizelimit", ctypes.c_uint64),
        ("lo_number", ctypes.c_uint32),
        ("lo_encrypt_type", ctypes.c_uint32),
        ("lo_encrypt_key_size", ctypes.c_uint32),
        ("lo_flags", ctypes.c_uint32),
        ("lo_file_name", ctypes.c_uint8 * LO_NAME_SIZE),
        ("lo_crypt_name", ctypes.c_uint8 * LO_NAME_SIZE),
        ("lo_encrypt_key", ctypes.c_uint8 * LO_KEY_SIZE),
        ("lo_init", ctypes.c_uint64 * 2),
    )


class LoopConfig(ctypes.Structure):
    _fields_ = (
        ("fd", ctypes.c_uint32),
        ("block_size", ctypes.c_uint32),
        ("info", LoopInfo64),
        ("reserved", ctypes.c_uint64 * 8),
    )


def node(number: int, dev: str = "/dev", sysfs: str = "/sys/block") -> str:
    """The path of loop device `number`, its node made when `dev` lacks it.

    The kernel makes a new loop device's node on the host's devtmpfs. A
    pod's /dev is its own tmpfs, copied when the container started, so a
    device LOOP_CTL_GET_FREE made later is missing there (nixidae#1963).
    The numbers come from sysfs, not from `7:number`: `max_part` shifts the
    minor."""
    device = f"{dev}/loop{number}"
    if os.path.exists(device):
        return device
    with open(f"{sysfs}/loop{number}/dev") as numbers:
        major, minor = (int(n) for n in numbers.read().strip().split(":"))
    try:
        os.mknod(device, stat.S_IFBLK | 0o600, os.makedev(major, minor))
    except FileExistsError:
        # Another mount made it between the check and here.
        pass
    return device


def config_for(backing_fd: int, name: bytes) -> LoopConfig:
    config = LoopConfig(fd=backing_fd)
    config.info.lo_flags = LO_FLAGS_READ_ONLY | LO_FLAGS_AUTOCLEAR
    stem = name[: LO_NAME_SIZE - 1]
    ctypes.memmove(config.info.lo_file_name, stem, len(stem))
    return config


@contextmanager
def attached(image: Path, control: str = "/dev/loop-control") -> Iterator[str]:
    """A loop device over `image`, read-only, its path yielded. Mount it
    inside the block: the device clears itself when its last user goes,
    so after the block it lives exactly as long as that mount."""
    backing = os.open(image, os.O_RDONLY | os.O_CLOEXEC)
    try:
        config = config_for(backing, os.fsencode(image))
        ctl = os.open(control, os.O_RDWR | os.O_CLOEXEC)
        try:
            for _ in range(ATTEMPTS):
                number = fcntl.ioctl(ctl, LOOP_CTL_GET_FREE)
                device = node(number)
                fd = os.open(device, os.O_RDONLY | os.O_CLOEXEC)
                try:
                    fcntl.ioctl(fd, LOOP_CONFIGURE, config)
                except OSError as error:
                    os.close(fd)
                    if error.errno == errno.EBUSY:
                        continue
                    raise OSError(error.errno, f"LOOP_CONFIGURE {device} for {image}: {error.strerror}") from error
                try:
                    yield device
                finally:
                    os.close(fd)
                return
        finally:
            os.close(ctl)
    finally:
        os.close(backing)
    raise OSError(errno.EBUSY, f"no free loop device for {image} after {ATTEMPTS} attempts")
