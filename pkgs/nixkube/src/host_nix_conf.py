# SPDX-License-Identifier: Apache-2.0

"""The settings of the host's Nix, read from its /etc/nix/nix.conf under the
mount of the host's root.

A link there names a path of the host: NixOS's nix.conf is an absolute link
through /etc/static. Opened as it is, it names a path of this container,
mostly one that is not there, and the host then looks as if it set nothing.
"""

from __future__ import annotations

import errno
import os
from collections import deque
from pathlib import Path
from typing import Final

NIX_CONF: Final = Path("/etc/nix/nix.conf")
DEFAULT_START_ID: Final = 0x34000000
"""Nix's own default (`local-settings.hh`)."""
MAX_LINKS: Final = 40
"""The kernel's limit for one lookup."""
MAX_INCLUDES: Final = 100


class HostConfigError(Exception):
    """What the host's Nix uses is not known."""


def in_root(root: Path, path: Path) -> Path:
    """The place of the host's absolute *path* under *root*, with each link followed as the host does."""
    here = root
    left = deque(path.parts[1:])
    links = 0
    while left:
        part = left.popleft()
        if part == "..":
            here = here if here == root else here.parent
            continue
        found = here / part
        if not found.is_symlink():
            here = found
            continue
        links += 1
        if links > MAX_LINKS:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(path))
        target = found.readlink()
        if target.is_absolute():
            here = root
        left.extendleft(reversed([p for p in target.parts if p != "/"]))
    return here


def settings(root: Path) -> dict[str, str]:
    """Each setting of the host's nix.conf and the files it includes; the last value counts, as in Nix
    (`configuration.cc`, `parseConfigFiles`)."""
    found: dict[str, str] = {}
    reads = 0

    def read(path: Path, *, optional: bool) -> None:
        nonlocal reads
        reads += 1
        if reads > MAX_INCLUDES:
            raise HostConfigError(f"{NIX_CONF} includes more than {MAX_INCLUDES} files")
        try:
            text = in_root(root, path).read_text(errors="surrogateescape")
        except FileNotFoundError:
            if optional:
                return
            raise HostConfigError(f"{path} is included and is not there") from None
        except OSError as error:
            raise HostConfigError(f"{path} cannot be read: {error.strerror}") from None
        for line in text.split("\n"):
            words = line.partition("#")[0].split()
            if not words:
                continue
            if words[0] in ("include", "!include") and len(words) == 2:
                read(path.parent / words[1], optional=words[0] == "!include")
            elif len(words) >= 2 and words[1] == "=":
                found[words[0]] = " ".join(words[2:])
            else:
                raise HostConfigError(f"{path} has a line that Nix refuses")

    read(NIX_CONF, optional=True)
    return found


def start_id(root: Path) -> int:
    """The first uid that the host's Nix gives a build with `auto-allocate-uids`."""
    value = settings(root).get("start-id")
    if value is None:
        return DEFAULT_START_ID
    if not (value.isascii() and value.isdigit()):
        raise HostConfigError("start-id is not a plain number")
    return int(value)
