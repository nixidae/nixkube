# SPDX-License-Identifier: Apache-2.0

"""`KeyedLocks` keeps a lock per key but evicts it once idle, so a
tenant-controlled key space (a unique `nixExpr` per pod) cannot grow the map
for the process lifetime (nixidae/security#37)."""

from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest
import structlog

from csi import csi_pb2
from kr8s.asyncio.objects import Pod
from src.csi import server
from src.csi.server import KeyedLocks, NodeServicer

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_distinct_keys_do_not_grow_the_map() -> None:
    locks = KeyedLocks()
    for index in range(1000):
        async with locks.guard(f"nixExpr-{index}"):
            pass
    assert locks._locks == {}


async def test_one_key_serializes_its_holders() -> None:
    locks = KeyedLocks()
    active = 0
    peak = 0

    async def worker() -> None:
        nonlocal active, peak
        async with locks.guard("k"):
            active += 1
            peak = max(peak, active)
            await anyio.lowlevel.checkpoint()
            active -= 1

    async with anyio.create_task_group() as tasks:
        for _ in range(5):
            tasks.start_soon(worker)

    assert peak == 1
    assert locks._locks == {}


async def test_distinct_keys_run_at_once() -> None:
    locks = KeyedLocks()
    active = 0
    peak = 0

    async def worker(key: str) -> None:
        nonlocal active, peak
        async with locks.guard(key):
            active += 1
            peak = max(peak, active)
            await anyio.lowlevel.checkpoint()
            await anyio.lowlevel.checkpoint()
            active -= 1

    async with anyio.create_task_group() as tasks:
        for index in range(5):
            tasks.start_soon(worker, f"k{index}")

    assert peak == 5
    assert locks._locks == {}


async def test_ref_shares_one_lock_and_unref_evicts_at_zero() -> None:
    locks = KeyedLocks()
    first = locks.ref("k")
    second = locks.ref("k")
    assert first is second
    locks.unref("k")
    assert "k" in locks._locks
    locks.unref("k")
    assert locks._locks == {}


class _Reached(Exception):
    """`build_primary_package` ran: the build-input guard did not collide with the volume lock."""


class _Stub:
    """A publish stream the collision path never writes to."""


def _publish_request(volume_id: str, *, nix_expr: str) -> csi_pb2.NodePublishVolumeRequest:
    return csi_pb2.NodePublishVolumeRequest(
        volume_id=volume_id,
        target_path="/run/nixkube-test/absent",
        volume_context={
            "csi.storage.k8s.io/pod.name": "p",
            "csi.storage.k8s.io/pod.namespace": "ns",
            "csi.storage.k8s.io/pod.uid": "pod-uid-1",
            "nixExpr": nix_expr,
        },
    )


async def test_a_build_input_equal_to_the_volume_id_does_not_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    """The build-input lock lives in its own map, so a tenant build input that
    equals the CSI volume id does not re-acquire the held per-volume lock
    (nixidae/security#71). Before the fix, one map made `guard(lock_key)`
    re-enter the volume lock, and `anyio.Lock` raised "already held"."""
    volume_id = "csi-deadbeef"
    pod = SimpleNamespace(raw={"spec": {}}, metadata=SimpleNamespace(uid="pod-uid-1"))

    async def fake_get(*_args: object, **_kwargs: object) -> object:
        return pod

    async def reached(*_args: object, **_kwargs: object) -> None:
        raise _Reached

    monkeypatch.setattr(server, "is_mount", lambda _path: False)
    monkeypatch.setattr(Pod, "get", fake_get)
    monkeypatch.setattr(server, "build_primary_package", reached)

    async with anyio.create_task_group() as tasks:
        servicer = NodeServicer("x86_64-linux", tasks)
        with pytest.raises(_Reached):
            await servicer._publish(
                _Stub(),  # type: ignore[arg-type]  # the collision path sends no message
                _publish_request(volume_id, nix_expr=volume_id),
                structlog.get_logger(),
                farm=False,
                store_volume=None,
                runner_root=None,
                start_time=0.0,
            )
        tasks.cancel_scope.cancel()


async def test_a_cancelled_waiter_drops_its_reference() -> None:
    locks = KeyedLocks()
    held = anyio.Event()

    async def holder() -> None:
        async with locks.guard("k"):
            held.set()
            await anyio.sleep_forever()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(holder)
        await held.wait()
        # A second caller blocks on the held lock, then is cancelled. Its
        # reference must be dropped, or the key leaks on the cancel path.
        with anyio.move_on_after(0.1):
            async with locks.guard("k"):
                pass
        assert "k" in locks._locks  # the holder's reference remains
        tasks.cancel_scope.cancel()

    assert locks._locks == {}
