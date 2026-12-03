# SPDX-License-Identifier: Apache-2.0
"""The process the mount worker and the pod store's writer each run in: forked from a forkserver.

Each worker changes its whole process (setns, chroot, setuid), so it needs a process of its own, and it may not be a
fork of the daemon: fork is unsafe inside asyncio. `spawn` met both, but started a new interpreter that imported
the worker's modules for each container: on sg1 (2026-12-03, a fan-out of 2000 build pods) the mount took 1.23 s
at the median and the store's writer 1.03 s, and a container waited for both before it started.

A forkserver is a process of its own, single-threaded, that never ran the daemon's event loop. It imports the
worker modules once (`PRELOAD`) and forks a child for each worker.
"""

from __future__ import annotations

import multiprocessing
import multiprocessing.forkserver

PRELOAD = ["src.nri.mount", "src.nri.pod_store"]

CONTEXT = multiprocessing.get_context("forkserver")
CONTEXT.set_forkserver_preload(PRELOAD)


def start() -> None:
    """Start the forkserver now, so the first container does not pay for its imports. It blocks."""
    multiprocessing.forkserver.ensure_running()
