# SPDX-License-Identifier: Apache-2.0

import contextlib
from pathlib import Path

import structlog
from pynixd import startup
from pynixd.config import LocalSocketStoreSpec, PynixdSettings
from pynixd.instance import Server
from pynixd.serde import StoreId
from pynixd.serving import serving

from .setup import configure_logging, install_nss

log = structlog.get_logger(__name__)


async def _main() -> None:
    settings = PynixdSettings()
    configure_logging(settings.log_level)
    log.info("pynixd_nixkube_starting")
    install_nss()

    # `spec.to_store`, not `LocalSocketStore(spec)`. See central_main.py.
    local_store = LocalSocketStoreSpec(
        store_id=StoreId("local"),
        store_path=Path("/"),
        managed=False,
        monitor=False,
    ).to_store(str(StoreId("local")))

    server = Server(stores={StoreId("local"): local_store}, settings=settings)

    async with serving(server) as stop:
        log.info("pynixd_nixkube_running")
        await stop.wait()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        startup.run(_main)
