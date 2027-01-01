# SPDX-License-Identifier: Apache-2.0

"""Keep the store paths that `PynixdGCRoot` objects name (nixidae/nixidae#1223).

pynixd's `docs/design/kubernetes-gc-roots.md` is the design. One pass reads every object of the cluster, holds their
paths in memory, links them under `gcroots/kubernetes`, and writes each status. Nothing is kept between passes but the
hold.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import cache, partial
from typing import TYPE_CHECKING, Any, Final

import anyio
import anyio.lowlevel
import kr8s.asyncio as k8s
import structlog
from anyio.to_thread import run_sync
from kr8s import ALL
from kr8s.asyncio.objects import new_class
from prometheus_client import Gauge
from pynixd_store.roots import make_symlink
from pynixd_store.store_path import StorePath

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping, Sequence, Set as AbstractSet
    from pathlib import Path

    from pynixd_store.engine import StoreEngine

log = structlog.get_logger(__name__)

GROUP: Final = "nixkube.nixidae.org"
KIND: Final = "PynixdGCRoot"
PLURAL: Final = "pynixdgcroots"
# With the plural, or kr8s guesses one where its discovery does not know the kind.
PynixdGCRoot = new_class(KIND, version=f"{GROUP}/v1alpha1", namespaced=True, plural=PLURAL)

TREE: Final = "kubernetes"
"""Under `gcroots`. This module alone writes there, and removes what no object names."""

CALL_SECONDS: Final = 30.0
"""The limit of one call to the API server. kr8s waits forever, and a connection that a load balancer dropped never answers."""
PASS_SECONDS: Final = 60.0
"""Between two passes with no event: none tells of a deletion while no watch ran."""
ARRIVAL_SECONDS: Final = 2.0
"""Between two looks for the missing paths: the store tells nobody that a path came, and a person may wait for it."""
RETRY_SECONDS: Final = 5.0
"""After a pass that could not list. Until the first list, no collection deletes."""
GAP_SECONDS: Final = 1.0
"""After each pass: a writer that changes its object all the time does not make this one list all the time."""
OTHERS_SECONDS: Final = 5.0
"""For the statuses of objects that hold nothing, in one pass. The next pass goes on with the rest."""
WATCH_SECONDS: Final = 600.0
"""A watch opens again after this long, as a dropped connection looks like one with no events."""

WAITS_FOR: Final = f"the {KIND} objects of the cluster, which pynixd has not read since it started"


class Metrics:
    """Exported only by a central that reads the objects: elsewhere a 0 would say that the last pass was in 1970."""

    def __init__(self) -> None:
        self.waiting = Gauge(
            "pynixd_gc_roots_waiting",
            f"1 while no collection deletes, because no list of the {KIND} objects is complete yet",
        )
        self.last_pass = Gauge(
            "pynixd_gc_roots_last_pass_timestamp_seconds", f"When the last pass over the {KIND} objects ended"
        )
        self.objects = Gauge(
            "pynixd_gc_roots_objects",
            f"{KIND} objects in the namespaces that count, by whether each path is in the store and held",
            ["rooted"],
        )


metrics = cache(Metrics)


class Reason(StrEnum):
    """Why `Rooted` is what it is. The object's writer reads it."""

    ROOTED = "Rooted"
    PATHS_MISSING = "PathsMissing"
    INVALID_PATH = "InvalidPath"
    NOT_LINKED = "NotLinked"
    NAMESPACE_NOT_ALLOWED = "NamespaceNotAllowed"


@dataclass(frozen=True, slots=True)
class Root:
    """One object, as its list gave it."""

    raw: dict[str, Any]  # Any: the object as JSON; what is read of it is below
    namespace: str
    name: str
    counts: bool
    """Whether its namespace is one that holds paths."""
    paths: tuple[StorePath, ...]
    invalid: tuple[str, ...]

    def links(self) -> dict[str, str]:
        """Each link of the object, relative to the tree, and its store path.

        Named by the hash part alone: a whole base name with the suffix of a link that is being written is longer than
        a file name may be.
        """
        return {f"{self.namespace}/{self.name}/{path.hash_part()}": str(path) for path in self.paths}


def read_root(raw: dict[str, Any], namespaces: AbstractSet[str], store_dir: str) -> Root:
    """Check every path again: an object can be older than the schema that the API server checks with now."""
    metadata = raw["metadata"]
    spec: dict[str, Any] = raw.get("spec") or {}
    paths: dict[StorePath, None] = {}
    invalid: list[str] = []
    for text in spec.get("storePaths") or ():
        try:
            paths[StorePath.canonical_in_store(str(text), store_dir)] = None
        except ValueError:
            invalid.append(str(text))
    counts = metadata["namespace"] in namespaces
    return Root(
        raw=raw,
        namespace=metadata["namespace"],
        name=metadata["name"],
        counts=counts,
        paths=tuple(paths) if counts else (),
        invalid=tuple(invalid),
    )


def status_of(root: Root, valid: AbstractSet[StorePath], linked: AbstractSet[str], now: str) -> dict[str, Any]:
    """The status of *root*. *linked* are the links that are on the disk."""
    missing = sorted(str(path) for path in root.paths if path not in valid)
    if not root.counts:
        reason = Reason.NAMESPACE_NOT_ALLOWED
        message = "nixkube.pynixd.gcRoots.namespaces does not name this namespace, so pynixd holds nothing of it"
    # Before the next two: a writer reads each as "the other paths are held".
    elif not root.links().keys() <= linked:
        reason = Reason.NOT_LINKED
        message = "the paths are held only until pynixd restarts: the links could not be written"
    elif root.invalid:
        reason = Reason.INVALID_PATH
        message = f"not a store path: {', '.join(root.invalid)}"
    elif missing:
        reason = Reason.PATHS_MISSING
        message = "not in the store; each is held once it comes"
    else:
        reason = Reason.ROOTED
        message = "each path is in the store, and held"
    condition = {
        "type": "Rooted",
        "status": "True" if reason is Reason.ROOTED else "False",
        "reason": reason.value,
        "message": message,
        "observedGeneration": root.raw["metadata"].get("generation", 0),
        "lastTransitionTime": now,
    }
    for old in (root.raw.get("status") or {}).get("conditions") or ():
        if old.get("type") == condition["type"] and old.get("status") == condition["status"]:
            condition["lastTransitionTime"] = old.get("lastTransitionTime", now)
    return {"missing": missing, "conditions": [condition]}


def sync_links(tree: Path, wanted: Mapping[str, str]) -> set[str]:
    """Make *tree* hold *wanted*, and nothing else; the links that are right at the end.

    The new ones first, so a path that moves from one object to another always has a link. Blocks on the file system.
    """
    right: set[str] = set()
    failed: OSError | None = None
    for name, target in wanted.items():
        link = tree / name
        try:
            if not link.is_symlink() or os.readlink(link) != target:
                make_symlink(str(link), target)
            right.add(name)
        except OSError as exc:
            failed = exc
    if failed is not None:
        log.warning("gc_root_links_not_written", links=len(wanted) - len(right), error=str(failed))
    try:
        _remove_others(tree, wanted)
    except OSError as exc:
        # They hold more than somebody needs, until a later pass.
        log.warning("gc_root_links_not_removed", error=str(exc))
    return right


def _remove_others(tree: Path, wanted: Mapping[str, str]) -> None:
    for directory, folders, files in tree.walk(top_down=False):
        for entry in (*files, *(name for name in folders if (directory / name).is_symlink())):
            if str((directory / entry).relative_to(tree)) not in wanted:
                (directory / entry).unlink()
        if directory != tree and not any(directory.iterdir()):
            directory.rmdir()


class GCRoots:
    """The roots of one store from the objects of its cluster.

    Make it before the server of *engine* starts: from then on no collection deletes until the first pass read every
    object.
    """

    def __init__(self, engine: StoreEngine, namespaces: Sequence[str]) -> None:
        self.engine = engine
        self.namespaces = frozenset(namespaces)
        self._held: frozenset[str] = frozenset()
        self._holder: object | None = None
        self._missing: frozenset[str] = frozenset()
        self._changed = anyio.Event()
        if self.namespaces:
            engine.gc_waits_for = WAITS_FOR
            metrics().waiting.set(1)

    @property
    def _tree(self) -> Path:
        return self.engine.layout.state_dir / "gcroots" / TREE

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Follow the objects for as long as the block lasts. With no namespaces, remove the links of before."""
        if not self.namespaces:
            await run_sync(sync_links, self._tree, {})
            yield
            return
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(self._passes)
            tasks.start_soon(self._watch)
            log.info("gc_roots_started", namespaces=sorted(self.namespaces))
            try:
                yield
            finally:
                tasks.cancel_scope.cancel()

    async def _passes(self) -> None:
        while True:
            # Before the list: an event that comes during the pass asks for one more.
            self._changed = anyio.Event()
            wait = RETRY_SECONDS
            try:
                await self.one_pass()
                wait = PASS_SECONDS
            except Exception:
                # Not out of here: a task that fails ends central, and its running builds with it.
                log.warning(
                    "gc_roots_pass_failed", collections_wait=self.engine.gc_waits_for is not None, exc_info=True
                )
                # Nor a look for what came: the next pass would start at once, and fail the same way.
                self._missing = frozenset()
            await anyio.sleep(GAP_SECONDS)
            with anyio.move_on_after(wait):
                await self._until_something_changed()

    async def _until_something_changed(self) -> None:
        while not self._changed.is_set():
            if self._missing and await self._one_came():
                return
            with anyio.move_on_after(ARRIVAL_SECONDS if self._missing else None):
                await self._changed.wait()

    async def _one_came(self) -> bool:
        try:
            return bool(await self.engine.query_valid_paths(self._missing))
        except Exception:
            # As in a pass: a database that is away for a moment does not end central.
            log.warning("gc_roots_store_not_asked", exc_info=True)
            return False

    async def _watch(self) -> None:
        """Make a pass come early. What a watch misses, the pass of each minute finds."""
        while True:
            try:
                with anyio.move_on_after(WATCH_SECONDS):
                    api = await k8s.api()
                    async for _event in api.watch(f"{PLURAL}.{GROUP}", namespace=ALL, raw=True):
                        self._changed.set()
            except Exception:
                log.warning("gc_roots_watch_failed", exc_info=True)
            await anyio.sleep(RETRY_SECONDS)

    async def list_objects(self) -> list[dict[str, Any]]:
        """Every object of the cluster. All pages before the first is used: a later one can fail."""
        with anyio.fail_after(CALL_SECONDS):
            api = await k8s.api()
        found: list[dict[str, Any]] = []
        async with contextlib.aclosing(api.get(PynixdGCRoot, namespace=ALL, raw=True)) as pages:
            while True:
                # A limit for each page, and none for all: many objects in a namespace that does not count would pass it.
                with anyio.fail_after(CALL_SECONDS):
                    raw = await anext(pages, None)
                if raw is None:
                    return found
                found.append(dict(raw))

    async def patch_status(self, root: Root, patch: dict[str, Any]) -> None:
        """Send *patch* for the status of *root*."""
        with anyio.fail_after(CALL_SECONDS):
            target = PynixdGCRoot(root.raw, api=await k8s.api())
            await target.patch(patch, subresource="status")

    async def one_pass(self) -> None:
        """Make the store hold what the objects name now. Raises with nothing changed when they cannot be read."""
        store_dir = str(self.engine.layout.store_dir)
        roots: list[Root] = []
        for raw in await self.list_objects():
            roots.append(read_root(raw, self.namespaces, store_dir))
            await anyio.lowlevel.checkpoint()
        await self._hold(frozenset(str(path) for root in roots for path in root.paths))
        # Before the links: a full disk refuses them, and a collection is what makes space.
        self.engine.gc_waits_for = None
        metrics().waiting.set(0)

        wanted = {link: path for root in roots for link, path in root.links().items()}
        linked = await run_sync(partial(sync_links, self._tree, wanted))
        valid = await self.engine.query_valid_paths(sorted(self._held))
        self._missing = self._held - {str(path) for path in valid}
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        rooted = 0
        for root in (root for root in roots if root.counts):
            status = status_of(root, valid, linked, now)
            rooted += status["conditions"][0]["status"] == "True"
            await self._tell(root, status)
        # After those, and not for long: anybody who can write an object can make many.
        with anyio.move_on_after(OTHERS_SECONDS):
            for root in (root for root in roots if not root.counts):
                await self._tell(root, status_of(root, valid, linked, now))
        metrics().objects.labels(rooted="true").set(rooted)
        metrics().objects.labels(rooted="false").set(sum(root.counts for root in roots) - rooted)
        metrics().last_pass.set_to_current_time()

    async def _tell(self, root: Root, status: dict[str, Any]) -> None:
        """Write *status*, if it is another than the object has."""
        # The two checks of many objects run on the loop, with no other wait between them.
        await anyio.lowlevel.checkpoint()
        if status == root.raw.get("status"):
            return
        # Only to the object that was read: one of the same name that came since gets its own from the next pass.
        same = {key: root.raw["metadata"][key] for key in ("uid", "resourceVersion")}
        try:
            await self.patch_status(root, {"metadata": same, "status": status})
        except Exception as exc:
            log.info("gc_root_status_not_written", namespace=root.namespace, name=root.name, error=str(exc))

    async def _hold(self, paths: frozenset[str]) -> None:
        """Hold *paths* as an open session does, and then let go of what the pass before held."""
        if paths == self._held:
            return
        before, holder = self._holder, object()
        await self.engine.asked.note(paths, holder)
        self._holder, self._held = holder, paths
        if before is not None:
            self.engine.asked.release(before)
        log.info("gc_roots_held", paths=len(paths))
