# SPDX-License-Identifier: Apache-2.0

"""Which of the NRI hook's reports the daemon believes: its answer decides where root mounts."""

import stat
from pathlib import Path

import anyio
import pytest

from src.nri.zmq import ZeroMQServer

pytestmark = pytest.mark.asyncio

CONTAINER = "c" * 64
BUNDLE = "/run/containerd/io.containerd.runtime.v2.task/k8s.io/" + CONTAINER


async def reported(server: ZeroMQServer) -> tuple[int, str] | None:
    return await server.wait_for_pid(CONTAINER, timeout=0.05)


async def test_the_report_of_a_container_that_is_waited_for_is_believed() -> None:
    server = ZeroMQServer()
    server.pending_builds.add(CONTAINER)
    server.report(CONTAINER, 4321, BUNDLE)
    assert await reported(server) == (4321, BUNDLE)


async def test_a_report_for_a_container_nobody_waits_for_is_dropped() -> None:
    server = ZeroMQServer()
    server.report(CONTAINER, 4321, BUNDLE)
    server.pending_builds.add(CONTAINER)
    assert await reported(server) is None


async def test_a_second_report_does_not_replace_the_first() -> None:
    server = ZeroMQServer()
    server.pending_builds.add(CONTAINER)
    server.report(CONTAINER, 4321, BUNDLE)
    server.report(CONTAINER, 1, "/elsewhere")
    server.report(CONTAINER, 99, "/elsewhere")
    assert await reported(server) == (4321, BUNDLE)


@pytest.mark.parametrize(
    ("pid", "bundle"),
    [("4321", BUNDLE), (True, BUNDLE), (1, BUNDLE), (-4, BUNDLE), (4321, "relative"), (4321, ["/"]), (4321, "/a/../b")],
)
async def test_a_malformed_report_is_dropped_and_the_real_one_still_lands(pid: object, bundle: object) -> None:
    server = ZeroMQServer()
    server.pending_builds.add(CONTAINER)
    server.report(CONTAINER, pid, bundle)
    server.report(CONTAINER, 4321, BUNDLE)
    assert await reported(server) == (4321, BUNDLE)


async def test_only_the_owner_reaches_the_sockets(tmp_path: Path) -> None:
    directory = tmp_path / "hook"
    directory.mkdir(mode=0o755)
    server = ZeroMQServer(str(directory))
    await server.initialize()
    try:
        assert stat.S_IMODE((await anyio.Path(directory).stat()).st_mode) == 0o700
    finally:
        server.shutdown()
