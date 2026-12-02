# SPDX-License-Identifier: Apache-2.0

"""Each entry point starts as `pynixd daemon` does: the open-files soft limit at the hard one, on uvloop.

A container starts at containerd's soft limit of 1024. sg1's central ran out at 192 SSH sessions, failed its liveness
probe, and refused builds with `Too many open files` (nixidae/nixidae#1822). It also ran on the asyncio loop.
"""

import resource
from collections.abc import Callable, Iterator
from typing import Any

import anyio
import pytest
import uvloop
from pynixd import startup

from pynixd_nixkube import __main__ as default_main, builder_main, central_main


@pytest.fixture
def low_soft_limit() -> Iterator[int]:
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, 512), hard))
    yield hard
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.mark.parametrize(
    "main", [central_main.main, builder_main.main, default_main.main], ids=["central", "builder", "default"]
)
def test_an_entry_point_starts_as_the_daemon_does(
    main: Callable[[], None], low_soft_limit: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[int, Any]] = []

    def run(*_args: Any, backend_options: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        seen.append((resource.getrlimit(resource.RLIMIT_NOFILE)[0], (backend_options or {}).get("loop_factory")))

    monkeypatch.setattr(anyio, "run", run)
    # The test process stays in its own mount namespace.
    monkeypatch.setattr(startup, "enter_private_mount_namespace", lambda: None)

    main()

    assert seen == [(low_soft_limit, uvloop.new_event_loop)]
