# SPDX-License-Identifier: Apache-2.0

import contextlib

import structlog
from pynixd import startup
from pynixd.config import PynixdSettings
from pynixd.instance import Server
from pynixd.serving import serving

from .central_store import LOCAL, builder_local_spec
from .setup import configure_logging, install_nss

log = structlog.get_logger(__name__)


async def _main() -> None:
    settings = PynixdSettings()
    configure_logging(settings.log_level)
    log.info("pynixd_nixkube_builder_starting")
    install_nss()

    # `spec.to_store`, not `LocalSocketStore(spec)`. See central_main.py. The
    # volume carries its own `db/db.sqlite`, so the fast paths have a database
    # to read here too.
    local_store = builder_local_spec(settings).to_store(str(LOCAL))

    server = Server(stores={LOCAL: local_store}, settings=settings)

    async with serving(server) as stop:
        log.info("pynixd_nixkube_builder_running")
        await stop.wait()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        startup.run(_main)
