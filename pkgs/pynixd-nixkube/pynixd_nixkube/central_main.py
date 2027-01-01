# SPDX-License-Identifier: Apache-2.0

import contextlib

import structlog
from pynixd import startup
from pynixd.config import PynixdSettings
from pynixd.instance import Server
from pynixd.serde import StoreId
from pynixd.serving import serving
from pynixd.store import Store
from pynixd.store.engine_store import EngineStore

from .builder_manager import BuilderManager
from .central_store import LOCAL, central_local_spec
from .config import NixkubeCentralSettings
from .gc_roots import GCRoots
from .setup import configure_logging, install_nss

log = structlog.get_logger(__name__)


async def _main() -> None:
    pynixd_settings = PynixdSettings()
    configure_logging(pynixd_settings.log_level)
    log.info("pynixd_nixkube_central_starting")
    install_nss()

    settings = NixkubeCentralSettings()

    # `to_stores` and so `spec.to_store`, never `LocalSocketStore(spec)`. That
    # name is a legacy re-export of `LocalStore`: it picks the store without
    # the SQLite fast paths and serves the store as a relay. Every pod logged
    # `local_store_db_disabled` and answered every QueryValidPaths over the
    # daemon socket.
    pynixd_settings.stores[str(LOCAL)] = central_local_spec(pynixd_settings)
    stores: dict[StoreId, Store] = pynixd_settings.to_stores()

    local = stores[LOCAL]
    if not isinstance(local, EngineStore):
        raise TypeError(f"central manages its store, and {LOCAL} is a {type(local).__name__}")
    # Before the server starts: a client that came first could collect what only an object names.
    gc_roots = GCRoots(local.engine, [name for name in settings.gc_root_namespaces.split(",") if name])

    server = Server(stores=stores, settings=pynixd_settings)

    # `serving`, not a bare `async with server`: SIGTERM then closes the server, and a rollout ends builds cleanly.
    async with serving(server) as stop, contextlib.AsyncExitStack() as stack:
        await stack.enter_async_context(gc_roots.running())
        # A stack, because the manager is conditional and its lifetime is a
        # block.
        if settings.kube_namespace:
            await stack.enter_async_context(
                BuilderManager(
                    server=server,
                    namespace=settings.kube_namespace,
                    max_builders=settings.builder_max,
                    min_builders=settings.builder_min,
                    idle_timeout=settings.idle_timeout,
                    systems=[s.strip() for s in settings.systems.split(",") if s.strip()],
                    startup_timeout=settings.builder_startup_timeout,
                    backoff_cap=settings.builder_backoff_cap,
                    max_age=settings.builder_max_age,
                ).running()
            )

        log.info("pynixd_nixkube_central_running")
        await stop.wait()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        startup.run(_main)
