# SPDX-License-Identifier: Apache-2.0

import contextlib
import os
from pathlib import Path
from typing import Final

import anyio.to_thread
import structlog
from pynixd import startup
from pynixd.config import PynixdSettings
from pynixd.instance import Server
from pynixd.serving import serving
from pynixd_store.add import delete_path

from .central_store import LOCAL, builder_local_spec
from .setup import configure_logging, install_nss

log = structlog.get_logger(__name__)

POD_ENV: Final = "KUBE_POD_NAME"
"""The builder DaemonSet sets it (`kubenix/node-builders.nix`)."""
HOST_STORE_ENV: Final = "HOST_STORE"
"""``true``: `/nix` is the host's. The CSI volume with this pod's program keeps it from the host's collector."""
BUILD_VOLUME: Final = Path("/build")
BUILD_DIR: Final = "nix"
"""`build-dir` on the volume (`kubenix/node-builders.nix`)."""


def root_own_closure(nix: Path) -> None:
    """Make what this pod runs from a root of its store.

    The volume holds that closure beside the inputs of the builds, and only the link `/nix/var/result` names it, which
    is no root. A collection deleted this program's own libraries (nixidae/nixidae#2207). So a failure ends the pod.
    """
    own = (nix / "var/result").readlink()
    root = nix / "var/nix/gcroots/nixkube-pod"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.unlink(missing_ok=True)
    root.symlink_to(own)


def close_to_others(volume: Path) -> None:
    """Take the write permission of others from *volume*: Kubernetes makes an `emptyDir` with mode 0777, and pynixd
    refuses a build directory below one that a build user may write."""
    volume.chmod(0o755)


def remove_left_builds(volume: Path) -> None:
    """Delete what a killed container of this pod left in its build directory.

    The volume is this pod's alone, an ``emptyDir`` or an ephemeral claim, so no build of another builder is there.
    A volume that two pods share breaks this: an update runs both at once.
    """
    delete_path(volume / BUILD_DIR)


async def _main() -> None:
    if os.environ.get(HOST_STORE_ENV) == "true":
        await anyio.to_thread.run_sync(close_to_others, BUILD_VOLUME)
        await anyio.to_thread.run_sync(remove_left_builds, BUILD_VOLUME)
    else:
        await anyio.to_thread.run_sync(root_own_closure, Path("/nix"))
    settings = PynixdSettings()
    if (pod := os.environ.get(POD_ENV)) and settings.reverse_initiator.store_id is None:
        # The pod's name, not the node's: two pods of the DaemonSet serve one node while the older one leaves.
        settings.reverse_initiator.store_id = pod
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
        if settings.reverse_initiators:
            # Until central took the last build away: the next pod builds beside this one. The kubelet sends one
            # SIGTERM; a second one would end these builds. No signal receiver here, `serving` has the process's one.
            await server.leave()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        startup.run(_main)
