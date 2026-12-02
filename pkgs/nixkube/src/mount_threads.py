# SPDX-License-Identifier: Apache-2.0

"""The worker threads that read and change the mount table.

The event loop starts each new worker thread itself and waits until that thread
holds the GIL. Measured in vivarium (issue #1829): 40 unpublishes at once, each
in a new thread beside 39 others parsing a 25k-line mount table, held the loop
in `Thread.start` for 6.7 s. A few threads, kept and reused, start once. More
would buy nothing: the kernel takes one lock for every change to the table.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

import anyio
import anyio.to_thread
from anyio.lowlevel import RunVar

MOUNT_THREADS: Final = 4

_limiter: RunVar[anyio.CapacityLimiter] = RunVar("mount_threads")


def mount_threads() -> anyio.CapacityLimiter:
    """This event loop's limiter: one per loop, as anyio's own default is."""
    try:
        return _limiter.get()
    except LookupError:
        limiter = anyio.CapacityLimiter(MOUNT_THREADS)
        _limiter.set(limiter)
        return limiter


async def in_mount_thread[*Ts, T](func: Callable[[*Ts], T], *args: *Ts) -> T:
    """`func(*args)` in one of the mount table's threads."""
    return await anyio.to_thread.run_sync(func, *args, limiter=mount_threads())
