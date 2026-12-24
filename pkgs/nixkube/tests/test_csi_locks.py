# SPDX-License-Identifier: Apache-2.0

"""`KeyedLocks` keeps a lock per key but evicts it once idle, so a
tenant-controlled key space (a unique `nixExpr` per pod) cannot grow the map
for the process lifetime (nixidae/security#37)."""

from __future__ import annotations

import anyio
import pytest

from src.csi.server import KeyedLocks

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
