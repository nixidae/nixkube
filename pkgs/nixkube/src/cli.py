# SPDX-License-Identifier: Apache-2.0

import logging
from pathlib import Path

import anyio
import anyio.to_thread
import huggorm
import structlog

from . import metrics, readiness, tracing
from .build_pods import install_profiles
from .cache import cache_probe_loop
from .constants import (
    APPSTARTER_WANTED,
    HOST_MOUNT_PATH,
    HOST_STORE,
    KUBE_NODE_NAME,
    METRICS_ADDR,
    METRICS_ENABLED,
    METRICS_PORT,
    NAMESPACE,
    NIX_BUILD_TIMEOUT,
    NIXKUBE_REGISTRY_PORT,
    NODE_STORE_BUILDS,
    NODE_STORE_THREADS,
    NRI_ENABLED,
    NRI_PLUGIN_IDX,
    NRI_PLUGIN_NAME,
    NRI_REGISTRY_ENABLED,
    PYNIXD_ENABLED,
    READINESS_PORT,
    VERIFY_STORE_PATHS,
)
from .csi.server import csi_serve
from .gc_task import gc_loop
from .log_config import LOGGING_CONFIG, configure_logging, read_logging_config
from .migrate import migrate
from .nix import get_current_system
from .nri.server import nri_serve
from .retire import retire_loop
from .startup import run_setup
from .store_server import supervise_store_server
from .supervision import supervised


def log_effective_log_config(renderer: str) -> None:
    """Print the effective logging configuration for debugging.

    Uses print() instead of logger to ensure output is always visible
    regardless of configured log levels.
    """
    root = logging.getLogger()
    lines = [
        "Effective logging configuration:",
        f"  structlog renderer: {renderer}",
        f"  Root logger: level={logging.getLevelName(root.level)}",
    ]
    for name in sorted(logging.Logger.manager.loggerDict.keys()):
        log = logging.getLogger(name)
        if log.level != logging.NOTSET:
            lines.append(f"  Logger '{name}': level={logging.getLevelName(log.level)}")
    print("\n".join(lines))


def log_effective_app_config() -> None:
    """Print the effective application configuration for debugging.

    Uses print() instead of logger to ensure output is always visible
    regardless of configured log levels.
    """
    print(
        "Effective application configuration:\n"
        f"  {NIX_BUILD_TIMEOUT=}\n"
        f"  {PYNIXD_ENABLED=}\n"
        f"  {VERIFY_STORE_PATHS=}\n"
        f"  {HOST_MOUNT_PATH=}\n"
        f"  {NRI_PLUGIN_NAME=}\n"
        f"  {NRI_PLUGIN_IDX=}\n"
        f"  {NAMESPACE=}\n"
        f"  {KUBE_NODE_NAME=}"
    )


def store_loops(*, host_store: bool) -> frozenset[str]:
    """The loops that look after the store.

    A host-store node runs its own store server on its own socket
    (`NIX_DAEMON_SOCKET_PATH`): the store is shared, the server is not. The
    host's daemon cannot reach nixkube's substituters -- an in-cluster name
    and nixkube's SSH key -- so a pod whose closure the host lacked never
    started (sg1, 2026-11-19). No sweep: it deletes every unrooted path older
    than an hour and copies the whole store to the cache, the host's users'
    paths and the host's whole store. The host owns GC, and nixkube retires
    the separate store it used before. Issue #25.
    """
    if host_store:
        return frozenset({"store-server", "retire"})
    return frozenset({"store-server", "gc"})


async def async_main() -> None:
    """Run one-shot setup, then supervise the store server, GC, CSI, and NRI concurrently.

    Loads logging configuration from /etc/nix/logging.json (ConfigMap-mounted).
    Runs run_setup() to its end first, then spawns supervised tasks for the
    store server, the GC loop (on a host store the retire loop), the CSI
    server, and optionally the NRI plugin.

    One task group holds all of them, so a `CrashLoopError` out of any one
    cancels the rest and exits the process, and Kubernetes restarts the pod
    with backoff. That is what the group buys over `asyncio.gather`, which
    propagates the first exception and leaves its siblings running.
    """
    config = await anyio.to_thread.run_sync(read_logging_config)
    configure_logging(config or {})

    logger = structlog.get_logger("nixkube")
    if config is not None:
        logger.info("logging_config_loaded", path=str(LOGGING_CONFIG))
    else:
        logger.info("logging_config_fallback", path=str(LOGGING_CONFIG))

    log_effective_log_config((config or {}).get("renderer", "json"))
    log_effective_app_config()

    logger.info("nri_plugin", enabled=NRI_ENABLED)

    if METRICS_ENABLED:
        metrics.serve(port=METRICS_PORT, addr=METRICS_ADDR)
    await anyio.to_thread.run_sync(tracing.start)

    # Before anything reads the state or serves a pod. An error ends the process (`migrate.py`).
    await anyio.to_thread.run_sync(migrate)
    await run_setup()
    # Not fatal: a crash here would stop CSI and NRI on the node for a mode only
    # build pods use. A build pod without its profile fails at container
    # create, where its own events say so.
    try:
        await anyio.to_thread.run_sync(install_profiles)
    except (OSError, RuntimeError):
        logger.exception("seccomp_profiles_failed")

    async with anyio.create_task_group() as tg:
        loops = store_loops(host_store=HOST_STORE)
        logger.info("store_loops", host_store=HOST_STORE, loops=sorted(loops))
        if "store-server" in loops:
            tg.start_soon(supervise_store_server, name="store-server")
        if "gc" in loops:
            tg.start_soon(gc_loop, name="gc")
        if "retire" in loops:
            tg.start_soon(retire_loop, name="retire")
        tg.start_soon(cache_probe_loop, name="cache-probe")
        system = get_current_system()
        node_env = await anyio.to_thread.run_sync(lambda: readiness.read_node_env(APPSTARTER_WANTED, system))
        readiness.log_node_env(node_env, system)
        # Not supervised: it returns only when it cannot bind, and a restart
        # loop around that would end the process the driver runs in.
        # `None`: the node's own store. `start_soon`'s typing takes every positional argument.
        # The registry runs in this process with the NRI plugin; `/readyz` asks it when it serves.
        registry_port = NIXKUBE_REGISTRY_PORT if NRI_ENABLED and NRI_REGISTRY_ENABLED else None
        tg.start_soon(
            readiness.serve, node_env, READINESS_PORT, readiness.CSI_SOCKET, None, registry_port, name="readiness"
        )
        # Not supervised. It has nothing to crash on, and a restart loop
        # around a sampler would report on itself.
        tg.start_soon(metrics.LoopLagMonitor().run, name="loop-lag")
        tg.start_soon(
            supervised,
            lambda: csi_serve(socket_path=Path("/csi/nixkube/csi.sock")),
            "csi",
            name="csi",
        )
        if NRI_ENABLED:
            tg.start_soon(supervised, nri_serve, "nri", name="nri")


def main() -> None:
    """Entry point for the nixkube daemon."""
    if NODE_STORE_BUILDS >= NODE_STORE_THREADS:
        raise SystemExit(f"NODE_STORE_BUILDS={NODE_STORE_BUILDS} must leave threads of NODE_STORE_THREADS free")
    # Before the first store call: a running pool keeps its size.
    huggorm.set_pool_size(NODE_STORE_THREADS)
    anyio.run(async_main, backend="asyncio")


if __name__ == "__main__":
    main()
