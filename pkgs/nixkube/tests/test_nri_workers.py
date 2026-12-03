"""The NRI workers run in children of a forkserver that preloaded their modules (`src/nri/workers.py`)."""

from __future__ import annotations

import importlib
import os

from src.nri import workers


def _report(queue: object) -> None:
    import sys

    queue.put((os.getpid(), "src.nri.mount" in sys.modules, "src.nri.pod_store" in sys.modules))  # type: ignore[attr-defined]


def test_the_preloaded_modules_import() -> None:
    for name in workers.PRELOAD:
        importlib.import_module(name)


def test_a_worker_runs_in_a_child_with_its_modules_loaded() -> None:
    assert workers.CONTEXT.get_start_method() == "forkserver"
    queue = workers.CONTEXT.Queue()
    process = workers.CONTEXT.Process(target=_report, args=(queue,))
    process.start()
    process.join(timeout=60)
    assert process.exitcode == 0
    pid, mount, pod_store = queue.get(timeout=5)
    assert pid != os.getpid()
    assert mount
    assert pod_store
