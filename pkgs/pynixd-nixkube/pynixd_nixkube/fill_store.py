# SPDX-License-Identifier: Apache-2.0

"""Start the store of a builder on a volume of its own: ``pynixd-nixkube-fill-store SEED STORE``.

*SEED* is the ``/nix`` that the node's CSI driver mounts: what the builder runs, and a database that knows it. It shares its
files with the node's store, so it cannot be on another file system. This copies it, and *STORE* then needs nothing of it.
"""

import ctypes
import os
import shutil
import sys
from pathlib import Path
from typing import Final

FILLED: Final = "var/nixkube/filled"
"""In the store once all of the copy is on the disk. A node that reboots runs this again for the same pod."""


def fill(seed: Path, store: Path) -> bool:
    """Whether it copied. A copy that did not end is made again from nothing."""
    if (store / FILLED).exists():
        return False
    if store.exists():
        _remove(store)
    shutil.copytree(seed, store, symlinks=True)
    _sync(store)
    (store / FILLED).parent.mkdir(parents=True, exist_ok=True)
    (store / FILLED).touch()
    return True


def _remove(tree: Path) -> None:
    # A store path's directories are read-only, also to root without CAP_DAC_OVERRIDE.
    for directory, _, _ in tree.walk():
        directory.chmod(0o755)
    shutil.rmtree(tree)


def _sync(path: Path) -> None:
    """``syncfs``: the marker must not be older than the files it speaks for."""
    libc = ctypes.CDLL(None, use_errno=True)
    fd = os.open(path, os.O_RDONLY)
    try:
        if libc.syncfs(fd) != 0:
            raise OSError(ctypes.get_errno(), "syncfs", str(path))
    finally:
        os.close(fd)


def main() -> None:
    seed, store = map(Path, sys.argv[1:])
    print("filled" if fill(seed, store) else "already filled", store, file=sys.stderr)
