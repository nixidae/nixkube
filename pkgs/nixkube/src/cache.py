# SPDX-License-Identifier: Apache-2.0

"""The node's copies to pynixd, through huggorm. `docs/node-store.md`."""

from __future__ import annotations

import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import anyio.abc
import huggorm
import structlog

from .constants import (
    CACHE_PING_TIMEOUT_SECONDS,
    CACHE_PROBE_INTERVAL_SECONDS,
    CACHE_PROBE_RETRY_SECONDS,
    GC_COPY_TIMEOUT_SECONDS,
    PYNIXD_ENABLED,
)
from .metrics import (
    CACHE_COPIES,
    CACHE_COPY_ATTEMPTS,
    CACHE_COPY_DURATION,
    CACHE_LAST_CHECK,
    CACHE_REACHABLE,
)
from .nix.node_store import node_store_uri
from .supervision import detach
from .tracing import annotate, step

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from huggorm import AsyncStore, SecretKey, StorePath

logger = structlog.get_logger("nixkube.cache")

CACHE_STORE: Final = "ssh-ng://nix@pynixd"

# The secret half of `store_server.CLUSTER_PUBLIC_KEY`.
CLUSTER_SECRET_KEY: Final = Path("/etc/nix-key/nix_ed25519")

COPY_ATTEMPTS: Final = 6

# Prevent concurrent cache uploads of the same store paths.
# Uses frozenset of paths as key (all paths in a copy operation are serialized
# together), so only one copy_to_cache() call per unique path set can run at a
# time. `anyio.Lock` refuses a re-acquire by the task that holds it, where a
# semaphore of one deadlocks; nothing here re-enters, so that is a better
# failure and not a behaviour change.
copy_lock: defaultdict[frozenset[Path], anyio.Lock] = defaultdict(anyio.Lock)


@asynccontextmanager
async def _opened(uri: str) -> AsyncIterator[AsyncStore]:
    """A store of its own. Nix's `RemoteStore` refuses every call after one
    failed connect, so each ping and each copy attempt opens a fresh one."""
    store = huggorm.AsyncStore(uri)
    try:
        yield store
    finally:
        # Shielded: a deadline cancels the block, and the close with it.
        with anyio.CancelScope(shield=True):
            await store.aclose()


def _record(reachable: bool) -> None:
    """Write the answer and the moment it was taken.

    Both, together, at every exit. `CACHE_REACHABLE` alone cannot say
    whether a 0 means "the check failed" or "no check has run", and a node
    that has not built since it started is in the second state. Any branch
    that sets one and not the other puts the gauge back in that hole.
    """
    CACHE_REACHABLE.set(1 if reachable else 0)
    CACHE_LAST_CHECK.set(time.time())


async def check_cache_connectivity(cache: str = CACHE_STORE) -> bool:
    """Whether pynixd answers as a store right now, for `CACHE_REACHABLE`.

    **Only success is success, and failure is not fatal.** Every way of not
    getting a clean answer -- the ping timed out, the name did not resolve,
    the handshake failed or named no version -- is the same answer: no.
    Nothing on a mount path waits on it: the node's store server names pynixd
    as a substituter in its own nix.conf.
    """
    if not PYNIXD_ENABLED:
        # Not reported as unreachable: there is nothing to reach. The series
        # stays at whatever it was, which is 0 from the start.
        return False

    logger.debug("cache_connectivity_check")
    try:
        with anyio.fail_after(CACHE_PING_TIMEOUT_SECONDS):
            async with _opened(cache) as store:
                # A daemon client answers the version of the handshake, so
                # this takes a connection, as `nix store ping` does.
                version = await store.get_version()
    except Exception:
        # Deliberately every exception. This answers a yes/no question about
        # something outside the node, and there is no failure of it that a
        # mount should be made to care about.
        logger.warning("cache_connectivity_failed", exc_info=True)
        _record(reachable=False)
        return False

    if version is None:
        logger.warning("cache_connectivity_no_version", store=cache)
        _record(reachable=False)
        return False

    logger.debug("cache_connectivity_ok", version=version)
    _record(reachable=True)
    return True


def probe_delay(failures: int) -> float:
    """Seconds until the next ping, after `failures` failed pings in a row."""
    if failures == 0:
        return CACHE_PROBE_INTERVAL_SECONDS
    return min(CACHE_PROBE_RETRY_SECONDS * 2.0 ** (failures - 1), CACHE_PROBE_INTERVAL_SECONDS)


async def cache_probe_loop() -> None:
    """Keep `CACHE_REACHABLE` current, whether or not the node builds.

    It pings at startup, retries a failure with backoff, and pings on a
    schedule after that. A gauge set only by builds stays at 0 after one
    ping during a pynixd restart: on nixlab2 (#72) the ping failed 11 s
    before pynixd was Ready, the node built next 10 h later, and the
    unreachable alert fired for the whole 10 h.
    """
    if not PYNIXD_ENABLED:
        return
    failures = 0
    while True:
        failures = 0 if await check_cache_connectivity() else failures + 1
        await anyio.sleep(probe_delay(failures))


async def valid_derivers(store: AsyncStore, roots: list[StorePath]) -> list[StorePath]:
    """Each root's derivation, where the store holds it. A substituted path
    has none here, which is the normal case."""
    derivers: list[StorePath] = []
    for root in roots:
        deriver = (await store.query_path_info(root)).deriver()
        if deriver is not None and await store.is_valid_path(deriver):
            derivers.append(deriver)
    return derivers


async def build_sources(store: AsyncStore, derivers: list[StorePath]) -> list[StorePath]:
    """The closure of the derivations, without the derivations: the sources
    their builds read. What `nix path-info --recursive --derivation` adds."""
    if not derivers:
        return []
    return [path for path in await store.compute_fs_closure(derivers) if not path.is_derivation()]


async def _copied_paths(store: AsyncStore, package_paths: set[Path] | None) -> list[StorePath]:
    """Every path the copy offers: the store's own with `None`, else the
    packages' closures and their build sources."""
    if package_paths is None:
        return await store.query_all_valid_paths()
    roots = [await store.parse_store_path(str(path)) for path in package_paths]
    sources = await build_sources(store, await valid_derivers(store, roots))
    paths = [*await store.compute_fs_closure(roots), *sources]
    unique = {path.to_string(): path for path in paths if not path.is_derivation()}
    return [unique[name] for name in sorted(unique)]


async def sign_paths(store: AsyncStore, key: SecretKey, paths: list[StorePath]) -> int:
    """Sign each path with `key`, as `nix store sign` does. A path that has
    the signature already is not written to. Answers how many were signed."""
    signed = 0
    for path in paths:
        info = await store.query_path_info(path)
        signature = key.sign_detached(await store.fingerprint(info))
        if signature not in info.sigs():
            await store.add_signatures(path, [signature])
            signed += 1
    return signed


async def _sign(store: AsyncStore, key_file: Path, paths: list[StorePath]) -> None:
    """Sign, and report a failure rather than raise it: pynixd takes a path
    that a public cache signed, and any path from a trusted client."""
    try:
        key = huggorm.SecretKey((await anyio.Path(key_file).read_text()).strip())
        annotate("nixkube.copy.signed", await sign_paths(store, key, paths))
    except (OSError, huggorm.errors.NixError):
        logger.warning("sign_paths_failed", key_file=str(key_file), exc_info=True)


async def _copy_with_retries(store: AsyncStore, cache: str, paths: list[StorePath], copy_started: float) -> None:
    log = logger.bind(count=len(paths))
    for attempt in range(COPY_ATTEMPTS):
        if attempt > 0:
            backoff = min(5 * (2 ** (attempt - 1)), 60)
            log.warning("copy_retry", attempt=attempt, max_attempts=COPY_ATTEMPTS, backoff=backoff)
            await anyio.sleep(backoff)
        annotate("nixkube.copy.attempts", attempt + 1)
        # The deadline is what makes the retries reachable. With none, a
        # copy to an unreachable cache never returned, and `gc_loop` calls
        # this first: one stuck copy stopped collection on that node until
        # the pod restarted. Issue #38.
        try:
            with anyio.fail_after(GC_COPY_TIMEOUT_SECONDS):
                async with _opened(cache) as destination:
                    # The destination decides what it trusts. pynixd checks each
                    # signature unless `pynixd.trustClusterKey` is on, and does
                    # not trust the cluster's signing key by default (nixidae/nixidae#2098).
                    await store.copy_closure(destination, paths, check_sigs=False)
        except TimeoutError:
            # It leaves through here rather than round the loop, so without
            # this the copy that issue #38 is about moves none of these
            # three series.
            CACHE_COPY_ATTEMPTS.labels(result="timeout").inc()
            CACHE_COPIES.labels(result="timeout").inc()
            CACHE_COPY_DURATION.observe(time.monotonic() - copy_started)
            raise
        except huggorm.errors.NixError as e:
            CACHE_COPY_ATTEMPTS.labels(result="error").inc()
            log.warning("copy_attempt_failed", attempt=attempt + 1, max_attempts=COPY_ATTEMPTS, error=str(e))
            continue
        CACHE_COPY_ATTEMPTS.labels(result="ok").inc()
        CACHE_COPIES.labels(result="ok").inc()
        # A copy that pynixd took is an answer from pynixd. A failed copy
        # says nothing here: it fails for reasons of its own.
        _record(reachable=True)
        log.debug("copy_to_cache_done")
        return
    CACHE_COPIES.labels(result="exhausted").inc()
    log.error("copy_to_cache_exhausted")


async def copy_to_cache(
    package_paths: set[Path] | None,
    *,
    source: str | None = None,
    cache: str = CACHE_STORE,
    key_file: Path = CLUSTER_SECRET_KEY,
) -> None:
    """Sign packages and their closures with the cluster key, and copy them
    to the cache.

    `None` copies every path in the node's store (used by GC). `source` is
    the node's store unless named.
    """
    if not PYNIXD_ENABLED:
        # There is no cache to copy to. Without this the node signs the
        # closure and then copies six times to a name that does not
        # resolve, sleeping 5, 10, 20, 40 and 60 seconds between the
        # attempts. Measured on a node with pynixd off: 135s of that per
        # container, and the same again on every GC pass.
        logger.debug("copy_to_cache_skipped", reason="pynixd_disabled")
        return

    if package_paths is not None and not package_paths:
        logger.debug("copy_to_cache_skipped", reason="no_paths")
        return

    lock_key = frozenset(package_paths) if package_paths is not None else frozenset()

    copy_started = time.monotonic()
    async with copy_lock[lock_key]:
        with step("store copy"):
            async with _opened(source or node_store_uri()) as store:
                try:
                    paths = await _copied_paths(store, package_paths)
                except huggorm.errors.NixError:
                    logger.warning("copy_to_cache_closure_failed", exc_info=True)
                    return
                annotate("nixkube.copy.paths", len(paths))
                await _sign(store, key_file, paths)
                await _copy_with_retries(store, cache, paths, copy_started)
        CACHE_COPY_DURATION.observe(time.monotonic() - copy_started)


def schedule_copy_to_cache(tasks: anyio.abc.TaskGroup, package_paths: set[Path]) -> None:
    """Copy in the background, so the caller does not wait for the network.

    `tasks` belongs to the server that is handling the request, so the copy
    dies with that server rather than outliving a restart. A copy that is
    lost that way is not lost for good: the GC cycle offers the whole store
    again on its next pass.
    """
    if not package_paths:
        return
    detach(tasks, copy_to_cache, package_paths, name="copy_to_cache")
