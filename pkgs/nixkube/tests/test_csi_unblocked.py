# SPDX-License-Identifier: Apache-2.0

"""The CSI handlers keep the event loop free: the loop answers Probe, and a blocked loop is a driver the
liveness probe kills. Issue nixidae/nixidae#1829: a burst of unpublishes on sg1 held it for 69 s."""

from __future__ import annotations

import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import anyio.abc
import anyio.to_thread
import pytest

from csi import csi_pb2
from src.csi import cleanup, server
from src.csi.identity import IdentityServicer
from src.csi.server import NodeServicer
from src.mount_threads import MOUNT_THREADS

pytestmark = pytest.mark.anyio

BLOCK = 0.5
"""How long a faked blocking call holds whatever runs it."""

FREE = 0.2
"""The longest gap between two turns of the loop that counts as free."""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeStream[Req, Resp]:
    def __init__(self, request: Req) -> None:
        self.request = request
        self.sent: list[Resp] = []

    async def recv_message(self) -> Req:
        return self.request

    async def send_message(self, message: Resp) -> None:
        self.sent.append(message)


@asynccontextmanager
async def loop_gaps() -> AsyncIterator[list[float]]:
    """The gaps between turns of the loop while the block runs, longest first on exit."""
    gaps: list[float] = []

    async def tick() -> None:
        last = time.monotonic()
        while True:
            await anyio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    async with anyio.create_task_group() as tg:
        tg.start_soon(tick)
        try:
            yield gaps
        finally:
            tg.cancel_scope.cancel()
    gaps.sort(reverse=True)


def unpublish_request(pods: Path, volume_id: str) -> csi_pb2.NodeUnpublishVolumeRequest:
    target = pods / volume_id / "volumes/kubernetes.io~csi/nix/mount"
    return csi_pb2.NodeUnpublishVolumeRequest(volume_id=volume_id, target_path=str(target))


class Sweeps(list[set[str]]):
    """The active handles each sweep was given, and an event the first sweep sets: from a thread or the loop."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()


@pytest.fixture
def sweeps(monkeypatch: pytest.MonkeyPatch) -> Sweeps:
    """The active handles each sweep was given. kubelet still lists every volume: its vol_data.json files
    outlive the unpublish. Each sweep blocks for `BLOCK`, as one over a 60k-line mount table did."""
    calls = Sweeps()

    def sweep(active_handles: set[str]) -> None:
        calls.append(set(active_handles))
        calls.started.set()
        time.sleep(BLOCK)

    monkeypatch.setattr(server, "is_mount", lambda _path: False)
    monkeypatch.setattr(server, "detach_farm", lambda _volume: None)
    monkeypatch.setattr(
        server, "collect_active_volume_handles", lambda *_args, **_kwargs: {f"csi-{i}" for i in range(100)}
    )
    monkeypatch.setattr(server, "cleanup_stale_entries", sweep)
    return calls


async def test_an_unpublish_answers_and_leaves_the_loop_free_while_it_sweeps(tmp_path: Path, sweeps: Sweeps) -> None:
    async with anyio.create_task_group() as tasks:
        servicer = NodeServicer("x86_64-linux", "nixkube", tasks)
        stream: FakeStream[csi_pb2.NodeUnpublishVolumeRequest, csi_pb2.NodeUnpublishVolumeResponse] = FakeStream(
            unpublish_request(tmp_path, "csi-1")
        )
        async with loop_gaps() as gaps:
            with anyio.fail_after(BLOCK / 2):
                await servicer.NodeUnpublishVolume(stream)  # type: ignore[arg-type]
            assert stream.sent, "the unpublish did not answer"
            assert await anyio.to_thread.run_sync(sweeps.started.wait, 5), "no sweep"
            # The sweep's whole block, watched.
            await anyio.sleep(BLOCK)
        tasks.cancel_scope.cancel()

    assert gaps[0] < FREE, f"the loop stood still for {gaps[0]:.2f}s"


async def test_unpublish_evicts_its_volume_lock(tmp_path: Path, sweeps: Sweeps) -> None:
    """The handler's `guard` drops the volume-id key, so the lock map keeps no
    entry per unpublish (nixidae/security#37). The old `defaultdict` left the
    key in the map for the process lifetime."""
    NodeServicer.volume_locks._locks.clear()
    async with anyio.create_task_group() as tasks:
        servicer = NodeServicer("x86_64-linux", "nixkube", tasks)
        stream: FakeStream[csi_pb2.NodeUnpublishVolumeRequest, csi_pb2.NodeUnpublishVolumeResponse] = FakeStream(
            unpublish_request(tmp_path, "csi-evict")
        )
        with anyio.fail_after(BLOCK / 2):
            await servicer.NodeUnpublishVolume(stream)  # type: ignore[arg-type]
        assert NodeServicer.volume_locks._locks == {}, "the volume lock was not evicted"
        tasks.cancel_scope.cancel()


async def test_a_burst_of_unpublishes_sweeps_once_for_all_of_them(tmp_path: Path, sweeps: Sweeps) -> None:
    volumes = [f"csi-{i}" for i in range(30)]
    async with anyio.create_task_group() as tasks:
        servicer = NodeServicer("x86_64-linux", "nixkube", tasks)
        async with anyio.create_task_group() as burst:
            for volume in volumes:
                stream: FakeStream[csi_pb2.NodeUnpublishVolumeRequest, csi_pb2.NodeUnpublishVolumeResponse] = (
                    FakeStream(unpublish_request(tmp_path, volume))
                )
                burst.start_soon(servicer.NodeUnpublishVolume, stream)  # type: ignore[arg-type]
        assert await anyio.to_thread.run_sync(sweeps.started.wait, 5), "no sweep"
        # Nothing announces "no further sweep": long enough for two more than the fix allows.
        await anyio.sleep(3 * BLOCK)
        tasks.cancel_scope.cancel()

    # One sweep may have started before the burst ended, and one sweeps the rest.
    assert 1 <= len(sweeps) <= 2, f"{len(sweeps)} sweeps for one burst"
    # kubelet still lists the volumes it just unpublished; the sweep counts them as gone.
    listed = {f"csi-{i}" for i in range(100)}
    assert set().union(*(listed - active for active in sweeps)) == set(volumes)


async def test_a_burst_of_unpublishes_starts_few_worker_threads(
    tmp_path: Path, sweeps: Sweeps, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop starts each new worker thread itself, and waits until that thread holds the GIL. Measured in
    vivarium: 40 unpublishes at once, each in a new thread beside 39 others parsing a 25k-line mount table,
    held the loop in `Thread.start` for 6.7 s. A few threads, kept and reused, start once."""
    running = 0
    most = 0
    lock = threading.Lock()

    def take_down(_target: Path, _volume: Path) -> bool:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return False

    monkeypatch.setattr(server, "_take_down", take_down)
    async with anyio.create_task_group() as tasks:
        servicer = NodeServicer("x86_64-linux", "nixkube", tasks)
        async with anyio.create_task_group() as burst:
            for i in range(30):
                stream: FakeStream[csi_pb2.NodeUnpublishVolumeRequest, csi_pb2.NodeUnpublishVolumeResponse] = (
                    FakeStream(unpublish_request(tmp_path, f"csi-{i}"))
                )
                burst.start_soon(servicer.NodeUnpublishVolume, stream)  # type: ignore[arg-type]
        tasks.cancel_scope.cancel()

    assert most <= MOUNT_THREADS, f"{most} worker threads at once"


def test_the_sweep_reads_no_mount_table_for_volumes_kubelet_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gcroots, volumes = tmp_path / "gcroots", tmp_path / "volumes"
    for name in ("csi-1", "csi-2"):
        (gcroots / name).mkdir(parents=True)
        (volumes / name).mkdir(parents=True)
    monkeypatch.setattr(cleanup, "CSI_GCROOTS", gcroots)
    monkeypatch.setattr(cleanup, "CSI_VOLUMES", volumes)
    reads: list[Path] = []
    monkeypatch.setattr(cleanup, "target_is_mounted", lambda volume, *_args: reads.append(volume) or False)

    cleanup.cleanup_stale_entries({"csi-1", "csi-2"})

    assert reads == []
    assert sorted(p.name for p in gcroots.iterdir()) == ["csi-1", "csi-2"]


async def test_probe_answers_while_every_worker_thread_is_busy() -> None:
    """A publish burst fills anyio's default thread limiter. Probe must not queue behind it."""
    limiter = anyio.to_thread.current_default_thread_limiter()
    release = anyio.Event()

    def hold() -> None:
        anyio.from_thread.run(release.wait)

    stream: FakeStream[csi_pb2.ProbeRequest, csi_pb2.ProbeResponse] = FakeStream(csi_pb2.ProbeRequest())
    async with anyio.create_task_group() as tg:
        for _ in range(int(limiter.total_tokens)):
            tg.start_soon(anyio.to_thread.run_sync, hold)
        await anyio.sleep(0.05)
        assert limiter.available_tokens == 0
        with anyio.fail_after(1):
            await IdentityServicer().Probe(stream)  # type: ignore[arg-type]
        release.set()

    assert stream.sent and stream.sent[0].ready.value is Path("/nix/store").is_dir()
