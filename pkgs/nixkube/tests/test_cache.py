# SPDX-License-Identifier: Apache-2.0

"""The copy to pynixd, between chroot stores under the test's directory:
Nix's own client and store, no daemon and no network."""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import anyio
import huggorm
import pytest

from src.cache import (
    COPY_ATTEMPTS,
    build_sources,
    cache_probe_loop,
    check_cache_connectivity,
    copy_to_cache,
    probe_delay,
    sign_paths,
    valid_derivers,
)
from src.constants import (
    CACHE_PROBE_INTERVAL_SECONDS,
    CACHE_PROBE_RETRY_SECONDS,
)
from src.metrics import CACHE_COPIES, CACHE_REACHABLE

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from huggorm import AsyncStore, StorePath

pytestmark = pytest.mark.anyio

KEY_NAME = "cluster-1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def pynixd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.cache.PYNIXD_ENABLED", True)


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "nix_ed25519"
    path.write_text(huggorm.generate_secret_key(KEY_NAME).to_string())
    return path


@pytest.fixture
async def source(tmp_path: Path) -> AsyncIterator[AsyncStore]:
    store = huggorm.AsyncStore(str(tmp_path / "node"))
    try:
        yield store
    finally:
        await store.aclose()


@pytest.fixture
def no_sleep() -> Iterator[list[float]]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    with patch("src.cache.anyio.sleep", side_effect=sleep):
        yield slept


async def closure(store: AsyncStore) -> tuple[StorePath, StorePath]:
    leaf = await store.add_to_store("leaf", b"leaf\n")
    top = await store.add_to_store("top", b"top\n", references=[leaf])
    return leaf, top


async def as_path(store: AsyncStore, path: StorePath) -> Path:
    return Path(await store.print_store_path(path))


async def held(uri: str, path: StorePath) -> list[str] | None:
    """The key names that signed `path` in the store at `uri`, or None
    when it does not hold the path."""
    store = huggorm.AsyncStore(uri)
    try:
        if not await store.is_valid_path(path):
            return None
        return sorted(str(sig).split(":", 1)[0] for sig in (await store.query_path_info(path)).sigs())
    finally:
        await store.aclose()


def copies(result: str) -> float:
    # prometheus_client keeps the value in a private, untyped object.
    return float(CACHE_COPIES.labels(result=result)._value.get())


def reachable() -> float:
    return float(CACHE_REACHABLE._value.get())


@pytest.mark.usefixtures("pynixd")
async def test_the_closure_reaches_the_cache_signed(
    tmp_path: Path, source: AsyncStore, key_file: Path, no_sleep: list[float]
) -> None:
    leaf, top = await closure(source)
    cache = str(tmp_path / "cache")
    await copy_to_cache({await as_path(source, top)}, source=str(tmp_path / "node"), cache=cache, key_file=key_file)
    assert await held(cache, top) == [KEY_NAME]
    assert await held(cache, leaf) == [KEY_NAME], "the closure, not only the root"
    assert no_sleep == []


@pytest.mark.usefixtures("pynixd")
async def test_all_copies_every_path_of_the_store(tmp_path: Path, source: AsyncStore, key_file: Path) -> None:
    other = await source.add_to_store("other", b"other\n")
    _, top = await closure(source)
    cache = str(tmp_path / "cache")
    await copy_to_cache(None, source=str(tmp_path / "node"), cache=cache, key_file=key_file)
    assert await held(cache, other) is not None
    assert await held(cache, top) is not None


async def test_a_signed_path_is_not_signed_again(source: AsyncStore, key_file: Path) -> None:
    key = huggorm.SecretKey(key_file.read_text())
    leaf, top = await closure(source)
    assert await sign_paths(source, key, [leaf, top]) == 2
    assert await sign_paths(source, key, [leaf, top]) == 0


@pytest.mark.usefixtures("pynixd")
async def test_a_missing_key_still_copies(tmp_path: Path, source: AsyncStore) -> None:
    """pynixd takes an unsigned path from the node's trusted SSH user."""
    _, top = await closure(source)
    cache = str(tmp_path / "cache")
    await copy_to_cache(
        {await as_path(source, top)}, source=str(tmp_path / "node"), cache=cache, key_file=tmp_path / "absent"
    )
    assert await held(cache, top) == []


@pytest.mark.usefixtures("pynixd")
async def test_each_attempt_opens_the_cache_again(tmp_path: Path, source: AsyncStore, key_file: Path) -> None:
    """A file where the cache's directory goes fails the first attempt. The
    backoff removes it, so only a fresh store on the next attempt succeeds."""
    _, top = await closure(source)
    blocker = tmp_path / "blocked"
    blocker.write_text("")
    cache = str(blocker / "cache")
    slept: list[float] = []

    async def unblock(seconds: float) -> None:
        slept.append(seconds)
        blocker.unlink(missing_ok=True)

    with patch("src.cache.anyio.sleep", side_effect=unblock):
        await copy_to_cache({await as_path(source, top)}, source=str(tmp_path / "node"), cache=cache, key_file=key_file)
    assert slept == [5]
    assert await held(cache, top) == [KEY_NAME]


@pytest.mark.usefixtures("pynixd")
async def test_an_unreachable_cache_backs_off_and_gives_up(
    tmp_path: Path, source: AsyncStore, key_file: Path, no_sleep: list[float]
) -> None:
    CACHE_REACHABLE.set(0)
    exhausted = copies("exhausted")
    _, top = await closure(source)
    await copy_to_cache(
        {await as_path(source, top)},
        source=str(tmp_path / "node"),
        cache=f"unix://{tmp_path / 'no-socket'}",
        key_file=key_file,
    )
    assert no_sleep == [5, 10, 20, 40, 60]
    assert len(no_sleep) == COPY_ATTEMPTS - 1
    assert copies("exhausted") == exhausted + 1
    assert reachable() == 0, "a failed copy says nothing about pynixd"


@pytest.mark.usefixtures("pynixd")
async def test_a_copy_pynixd_took_says_it_is_reachable(tmp_path: Path, source: AsyncStore, key_file: Path) -> None:
    CACHE_REACHABLE.set(0)
    _, top = await closure(source)
    await copy_to_cache(
        {await as_path(source, top)}, source=str(tmp_path / "node"), cache=str(tmp_path / "cache"), key_file=key_file
    )
    assert reachable() == 1


@pytest.mark.parametrize("package_paths", [None, "a path"])
async def test_without_pynixd_nothing_is_copied(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: AsyncStore,
    key_file: Path,
    no_sleep: list[float],
    package_paths: str | None,
) -> None:
    monkeypatch.setattr("src.cache.PYNIXD_ENABLED", False)
    _, top = await closure(source)
    cache = tmp_path / "cache"
    await copy_to_cache(
        {await as_path(source, top)} if package_paths else None,
        source=str(tmp_path / "node"),
        cache=str(cache),
        key_file=key_file,
    )
    assert not cache.exists()
    assert await held(str(tmp_path / "node"), top) == [], "nothing signed either"
    assert no_sleep == []


@pytest.mark.usefixtures("pynixd")
async def test_no_paths_copy_nothing(tmp_path: Path, key_file: Path) -> None:
    cache = tmp_path / "cache"
    await copy_to_cache(set(), source=str(tmp_path / "node"), cache=str(cache), key_file=key_file)
    assert not cache.exists()


async def test_a_derivation_adds_its_sources_and_not_itself(source: AsyncStore) -> None:
    src = await source.add_to_store("src", b"src\n")
    drv = {
        "name": "thing",
        "version": 4,
        "system": "x86_64-linux",
        "builder": "/bin/sh",
        "args": [],
        "env": {"out": ""},
        "inputs": {"srcs": [src.to_string()], "drvs": {}},
        # A fixed output: a floating one needs the ca-derivations feature.
        "outputs": {"out": {"method": "flat", "hash": "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU="}},
    }
    deriver = await source.add_derivation(json.dumps(drv))
    assert [path.to_string() for path in await build_sources(source, [deriver])] == [src.to_string()]


async def test_an_added_path_has_no_deriver(source: AsyncStore) -> None:
    leaf, top = await closure(source)
    assert await valid_derivers(source, [leaf, top]) == []


@pytest.mark.usefixtures("pynixd")
async def test_a_store_that_answers_is_reachable(tmp_path: Path) -> None:
    CACHE_REACHABLE.set(0)
    assert await check_cache_connectivity(str(tmp_path / "cache")) is True
    assert reachable() == 1


@pytest.mark.usefixtures("pynixd")
async def test_no_socket_is_unreachable(tmp_path: Path) -> None:
    CACHE_REACHABLE.set(1)
    assert await check_cache_connectivity(f"unix://{tmp_path / 'no-socket'}") is False
    assert reachable() == 0


@pytest.mark.usefixtures("pynixd")
async def test_a_silent_cache_is_unreachable_within_the_ping_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The wait is paid per probe, so it cannot be the copy timeout. The
    socket listens and never answers the handshake."""
    monkeypatch.setattr("src.cache.CACHE_PING_TIMEOUT_SECONDS", 0.5)
    path = tmp_path / "silent"
    with socket.socket(socket.AF_UNIX) as silent:
        silent.bind(str(path))
        silent.listen()
        started = time.monotonic()
        with anyio.fail_after(10):
            assert await check_cache_connectivity(f"unix://{path}") is False
    assert time.monotonic() - started < 5


async def test_no_cache_asks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.cache.PYNIXD_ENABLED", False)
    with patch("src.cache.huggorm.AsyncStore") as opened:
        assert await check_cache_connectivity() is False
        await cache_probe_loop()
    opened.assert_not_called()


def test_the_probe_backs_off_to_its_interval() -> None:
    assert probe_delay(0) == CACHE_PROBE_INTERVAL_SECONDS
    assert probe_delay(1) == CACHE_PROBE_RETRY_SECONDS
    assert probe_delay(2) == CACHE_PROBE_RETRY_SECONDS * 2
    assert probe_delay(3) == CACHE_PROBE_RETRY_SECONDS * 4
    assert probe_delay(50) == CACHE_PROBE_INTERVAL_SECONDS


class _Stop(BaseException):
    pass


@pytest.mark.usefixtures("pynixd")
async def test_a_failed_ping_during_a_restart_clears_itself() -> None:
    """#72: a ping failed 11 s before pynixd was Ready, and the gauge stayed
    0 for 10 h because nothing pinged again until the next build."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 3:
            raise _Stop

    with (
        patch("src.cache.check_cache_connectivity", new=AsyncMock(side_effect=[False, False, True])),
        patch("src.cache.anyio.sleep", side_effect=sleep),
        pytest.raises(_Stop),
    ):
        await cache_probe_loop()

    assert slept == [
        CACHE_PROBE_RETRY_SECONDS,
        CACHE_PROBE_RETRY_SECONDS * 2,
        CACHE_PROBE_INTERVAL_SECONDS,
    ]
