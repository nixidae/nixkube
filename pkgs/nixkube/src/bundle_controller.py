# SPDX-License-Identifier: Apache-2.0
"""Keeps each NixKubeBundle alive while something can still start a pod from it.

A content-hashed NixKubeBundle drops out of the render when its paths change, and the deploy would prune it. A pod
that restarts, a rollback to an old ReplicaSet or ControllerRevision, or a CronJob's next Job would then find no
resource. So this controller adds every object whose pod template names a resource (`bundle.WATCHED`) to the
resource's ownerReferences. The garbage collector deletes the resource when the last of them is gone, and the
deploy keeps any object that has an owner (kappy's `_owner`).

Watches, no polling: each one begins with every object there is, then follows the changes. An object seen
before its resource is kept in `waiting` until the resource arrives.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Final

import anyio
import kr8s.asyncio
import structlog
from kr8s import ALL, NotFoundError, ServerError
from kr8s.asyncio.objects import APIObject, new_class

from .constants import NIXKUBE_REGISTRY_PORT
from .log_config import configure_logging, read_logging_config
from .nri.bundle import GROUP, KIND, PLURAL, VERSION, WATCHED, Owner, Watched, owner_patch, referenced

if TYPE_CHECKING:
    from kr8s.asyncio import Api

logger = structlog.get_logger("nixkube.bundles")

NixKubeBundle = new_class(KIND, version=VERSION, namespaced=True, plural=PLURAL)

# A watch that ends with an error starts again after this long, doubling to the cap.
RETRY_FIRST: Final = 1.0
RETRY_CAP: Final = 30.0
CONFLICT_RETRIES: Final = 5


async def read_bundle(namespace: str, name: str, api: Api | None = None) -> APIObject:
    """One GET by name. Not `NixKubeBundle.get`: kr8s retries a missing object for two seconds, and containerd gives
    an NRI plugin two seconds to answer, so the pod would see a timeout and not the reason."""
    api = api or await kr8s.asyncio.api()
    try:
        async with api.call_api("GET", version=VERSION, namespace=namespace, url=f"{PLURAL}/{name}") as response:
            return NixKubeBundle(response.json(), api=api)
    except ServerError as error:
        if error.response is not None and error.response.status_code == 404:
            raise NotFoundError(f"{KIND} {namespace}/{name}") from error
        raise


async def adopt(api: Api, namespace: str, name: str, owner: Owner) -> bool:
    """Add *owner* to the resource's owners. False when the resource is not there yet."""
    for _ in range(CONFLICT_RETRIES):
        try:
            resource = await read_bundle(namespace, name, api)
        except NotFoundError:
            return False
        patch = owner_patch(resource.raw, owner)
        if patch is None:
            return True
        try:
            await resource.patch(patch)
        except ServerError as error:
            if error.response is not None and error.response.status_code == 409:
                continue
            raise
        logger.info("owner_added", namespace=namespace, name=name, owner=f"{owner.kind}/{owner.name}")
        return True
    raise RuntimeError(f"{KIND} {namespace}/{name} kept changing while adding {owner.kind}/{owner.name}")


class Controller:
    def __init__(self, api: Api) -> None:
        self.api = api
        # Owners seen before their resource, by the resource they name.
        self.waiting: defaultdict[tuple[str, str], dict[str, Owner]] = defaultdict(dict)

    async def run(self) -> None:
        async with anyio.create_task_group() as tg:
            for watched in WATCHED:
                tg.start_soon(self._forever, watched.kind, partial(self._watch_users, watched))
            tg.start_soon(self._forever, KIND, self._watch_resources)

    async def _forever(self, kind: str, watch: Callable[[], Awaitable[None]]) -> None:
        """Run *watch* again whenever it ends: an API server restart or an expired resourceVersion ends one."""
        delay = RETRY_FIRST
        while True:
            try:
                await watch()
                delay = RETRY_FIRST
            except Exception:
                logger.warning("watch_failed", kind=kind, exc_info=True)
            await anyio.sleep(delay)
            delay = min(delay * 2, RETRY_CAP)

    async def _watch_users(self, watched: Watched) -> None:
        # Raw: a kr8s object converts each event's whole object to a python-box Box on the loop, 2.2 ms for an
        # 8.6 KB pod (nixidae/nixidae#1646), and this watches every pod of the cluster.
        async for event, obj in self.api.watch(watched.resource, namespace=ALL, raw=True):
            found = referenced(watched, obj, NIXKUBE_REGISTRY_PORT)
            if found is None:
                continue
            namespace, names, owner = found
            for name in names:
                await self._user(event, namespace, name, owner)

    async def _user(self, event: str, namespace: str, name: str, owner: Owner) -> None:
        if event == "DELETED":
            self.waiting[(namespace, name)].pop(owner.uid, None)
            return
        if await adopt(self.api, namespace, name, owner):
            return
        self.waiting[(namespace, name)][owner.uid] = owner
        # The resource may have arrived while `adopt` read: its ADDED found nothing waiting then.
        if await adopt(self.api, namespace, name, owner):
            self.waiting[(namespace, name)].pop(owner.uid, None)
        else:
            logger.info("owner_waiting", namespace=namespace, name=name, owner=f"{owner.kind}/{owner.name}")

    async def _watch_resources(self) -> None:
        async for event, obj in self.api.watch(f"{PLURAL}.{GROUP}", namespace=ALL, raw=True):
            if event != "ADDED":
                continue
            metadata: dict[str, object] = obj.get("metadata") or {}
            key = (str(metadata.get("namespace") or ""), str(metadata.get("name")))
            for owner in list(self.waiting.pop(key, {}).values()):
                await adopt(self.api, key[0], key[1], owner)


async def run() -> None:
    api = await kr8s.asyncio.api()
    logger.info("bundle_controller_started", namespace=os.environ.get("NAMESPACE"))
    await Controller(api).run()


def main() -> None:
    configure_logging(read_logging_config() or {})
    anyio.run(run, backend="asyncio")
