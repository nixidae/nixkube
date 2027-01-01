# SPDX-License-Identifier: Apache-2.0

"""The store keeps what `PynixdGCRoot` objects name (nixidae/nixidae#1223).

The store and its collections are real, in a directory of the test. The API server is a dict: `list_objects` answers with
its objects, and `patch_status` refuses what the API server would refuse.
"""

from __future__ import annotations

import errno
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import anyio
import pytest
from nix_daemon_protocol.protocol import GCAction, Verbosity
from pynixd.config import LocalSocketStoreSpec
from pynixd.serde import StoreId
from pynixd.store import local_store_for
from pynixd.store.engine_store import EngineStore
from pynixd_store.collect import GCOptions, GCSettings, Spare
from pynixd_store.errors import CollectionsWait
from pynixd_store.local_store_db import DatabaseError
from pynixd_store.store_path import StorePath

from pynixd_nixkube import gc_roots
from pynixd_nixkube.gc_roots import GCRoots, Reason

MISSING = "/nix/store/00000000000000000000000000000001-not-here"


class Cluster:
    """What an API server keeps of the objects, and the faults that a test gives it."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.version = 0
        self.fails: Exception | None = None
        self.status_fails: Exception | None = None
        self.statuses = 0

    def apply(self, name: str, *paths: str, namespace: str = "runners") -> dict[str, Any]:
        self.version += 1
        old = self.objects.get((namespace, name))
        generation = old["metadata"]["generation"] + 1 if old else 1
        uid = old["metadata"]["uid"] if old else f"uid-{self.version}"
        self.objects[namespace, name] = {
            "metadata": {
                "namespace": namespace,
                "name": name,
                "uid": uid,
                "resourceVersion": str(self.version),
                "generation": generation,
            },
            "spec": {"storePaths": list(paths)},
            **({"status": old["status"]} if old and "status" in old else {}),
        }
        return self.objects[namespace, name]

    def rooted(self, name: str, namespace: str = "runners") -> tuple[str, str]:
        (condition,) = self.objects[namespace, name]["status"]["conditions"]
        assert condition["observedGeneration"] == self.objects[namespace, name]["metadata"]["generation"]
        return condition["status"], condition["reason"]


class Roots(GCRoots):
    """:class:`GCRoots` with *cluster* in the place of the API server."""

    def __init__(self, store: EngineStore, cluster: Cluster, namespaces: tuple[str, ...] = ("runners",)) -> None:
        super().__init__(store.engine, namespaces)
        self.cluster = cluster

    async def list_objects(self) -> list[dict[str, Any]]:
        if self.cluster.fails is not None:
            raise self.cluster.fails
        return deepcopy(list(self.cluster.objects.values()))

    async def patch_status(self, root: gc_roots.Root, patch: dict[str, Any]) -> None:
        if self.cluster.status_fails is not None:
            raise self.cluster.status_fails
        now = self.cluster.objects[root.namespace, root.name]
        if any(now["metadata"][key] != value for key, value in patch["metadata"].items()):
            raise RuntimeError("409 Conflict")
        self.cluster.version += 1
        self.cluster.statuses += 1
        now["status"] = patch["status"]
        now["metadata"]["resourceVersion"] = str(self.cluster.version)


@asynccontextmanager
async def _store(root: Path) -> AsyncIterator[EngineStore]:
    spec = LocalSocketStoreSpec(
        store_id=StoreId("local"), store_path=root, managed=True, monitor=False, nix_bin=os.environ["NIX_BIN"]
    )
    store = local_store_for(spec)
    assert isinstance(store, EngineStore)
    async with store:
        # Else a path that the test itself asked about stays for 15 minutes.
        store.engine.asked.hold_seconds = 0
        yield store


async def _no_root(_path: str) -> None:
    """The client that added the path is gone."""


async def _add(store: EngineStore, name: str, *references: str) -> str:
    return str(await store.add_text_to_store(name, name.encode(), set(references), root=_no_root))


async def _collect(store: EngineStore) -> None:
    async def report(_level: Verbosity, _text: str) -> None:
        """No client."""

    await store.engine.collect_garbage(
        GCOptions(GCAction.DELETE_DEAD, spare=Spare.SESSIONS), settings=GCSettings(), report=report
    )


async def _here(store: EngineStore, *paths: str) -> list[bool]:
    valid = {str(path) for path in await store.engine.query_valid_paths(paths)}
    return [path in valid for path in paths]


def _links(store: EngineStore) -> dict[str, str]:
    tree = store.engine.layout.state_dir / "gcroots/kubernetes"
    return {str(link.relative_to(tree)): os.readlink(link) for link in tree.glob("*/*/*")}


@pytest.mark.asyncio
async def test_an_object_keeps_its_paths_and_their_closures_until_it_goes(tmp_path: Path) -> None:
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        needed = await _add(store, "needed")
        system, dead = await _add(store, "system", needed), await _add(store, "dead")
        roots = Roots(store, cluster)
        cluster.apply("one", system)
        await roots.one_pass()
        await _collect(store)
        assert await _here(store, system, needed, dead) == [True, True, False]
        assert cluster.rooted("one") == ("True", Reason.ROOTED)

        del cluster.objects["runners", "one"]
        await roots.one_pass()
        await _collect(store)
        assert await _here(store, system, needed) == [False, False]
        assert not (store.engine.layout.state_dir / "gcroots/kubernetes/runners").exists()


@pytest.mark.asyncio
async def test_a_present_path_stays_beside_a_missing_one_and_the_missing_one_from_when_it_comes(tmp_path: Path) -> None:
    """A writer names the next system before its build, beside the one that runs."""
    cluster = Cluster()
    async with _store(tmp_path / "a") as other, _store(tmp_path / "store") as store:
        following = await _add(other, "following")
        current = await _add(store, "current")
        roots = Roots(store, cluster)
        cluster.apply("one", current, following)
        await roots.one_pass()
        assert cluster.rooted("one") == ("False", Reason.PATHS_MISSING)
        assert cluster.objects["runners", "one"]["status"]["missing"] == [following]
        await _collect(store)
        assert await _here(store, current) == [True]

        assert await _add(store, "following") == following
        await _collect(store)
        assert await _here(store, current, following) == [True, True]
        await roots.one_pass()
        assert cluster.rooted("one") == ("True", Reason.ROOTED)
        assert cluster.objects["runners", "one"]["status"]["missing"] == []


@pytest.mark.asyncio
async def test_no_collection_deletes_before_every_object_is_read(tmp_path: Path) -> None:
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        system, before = await _add(store, "system"), await _add(store, "before")
        cluster.apply("one", before)
        process = Roots(store, cluster)
        await process.one_pass()
        links = _links(store)

        # A new process, with the links of before: `one` names another path now, and the API server does not answer.
        store.engine.asked.release(process._holder)
        cluster.apply("one", system)
        roots = Roots(store, cluster)
        cluster.fails = TimeoutError()
        with pytest.raises(TimeoutError):
            await roots.one_pass()
        with pytest.raises(CollectionsWait, match="PynixdGCRoot"):
            await _collect(store)
        assert _links(store) == links

        cluster.fails = None
        await roots.one_pass()
        await _collect(store)
        assert await _here(store, system, before) == [True, False]


@pytest.mark.asyncio
async def test_a_later_list_that_fails_changes_nothing(tmp_path: Path) -> None:
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        system = await _add(store, "system")
        roots = Roots(store, cluster)
        cluster.apply("one", system)
        await roots.one_pass()
        cluster.fails = RuntimeError("503")
        with pytest.raises(RuntimeError):
            await roots.one_pass()
        await _collect(store)
        assert await _here(store, system) == [True]


@pytest.mark.asyncio
async def test_a_full_disk_refuses_the_links_and_not_the_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else nothing makes space, and the links can never be written."""
    cluster = Cluster()

    def full(_link: str, _target: str) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    async with _store(tmp_path / "store") as store:
        system, dead = await _add(store, "system"), await _add(store, "dead")
        roots = Roots(store, cluster)
        cluster.apply("one", system, MISSING)
        cluster.apply("two", system, "/etc/passwd")
        with monkeypatch.context() as patch:
            patch.setattr(gc_roots, "make_symlink", full)
            await roots.one_pass()
        # Not `PathsMissing`: a writer reads that as "the others are held for good".
        assert cluster.rooted("one") == ("False", Reason.NOT_LINKED)
        assert cluster.rooted("two") == ("False", Reason.NOT_LINKED)
        await _collect(store)
        assert await _here(store, system, dead) == [True, False]
        await roots.one_pass()
        assert cluster.rooted("one") == ("False", Reason.PATHS_MISSING)
        assert set(_links(store).values()) == {system, MISSING}


@pytest.mark.asyncio
async def test_one_bad_object_costs_the_others_nothing(tmp_path: Path) -> None:
    cluster = Cluster()
    long = "n" * 253
    async with _store(tmp_path / "store") as store:
        good, beside, elsewhere = [await _add(store, name) for name in ("good", "beside", "elsewhere")]
        cluster.apply("bad", beside, "/nix/store/../etc/passwd", f"{good}/bin")
        cluster.apply("outside", elsewhere, namespace="tenant")
        cluster.apply(long, good)
        roots = Roots(store, cluster)
        await roots.one_pass()
        await _collect(store)
        assert cluster.rooted("bad") == ("False", Reason.INVALID_PATH)
        assert cluster.rooted("outside", "tenant") == ("False", Reason.NAMESPACE_NOT_ALLOWED)
        assert cluster.rooted(long) == ("True", Reason.ROOTED)
        assert await _here(store, good, beside, elsewhere) == [True, True, False]


@pytest.mark.asyncio
async def test_a_status_goes_only_to_the_object_that_was_read(tmp_path: Path) -> None:
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        system = await _add(store, "system")
        roots = Roots(store, cluster)
        cluster.apply("one", system)
        listed = await roots.list_objects()
        del cluster.objects["runners", "one"]
        cluster.apply("one", MISSING)

        async def stale() -> list[dict[str, Any]]:
            return listed

        roots.list_objects = stale  # type: ignore[method-assign]  # a list that the object changed after
        await roots.one_pass()
        assert "status" not in cluster.objects["runners", "one"]


@pytest.mark.asyncio
async def test_an_unchanged_status_is_not_written_again(tmp_path: Path) -> None:
    """Each write is an event, and each event a pass."""
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        cluster.apply("one", await _add(store, "system"))
        roots = Roots(store, cluster)
        for _ in range(3):
            await roots.one_pass()
        assert cluster.statuses == 1


@pytest.mark.asyncio
async def test_with_no_namespaces_the_links_go_and_collections_run(tmp_path: Path) -> None:
    cluster = Cluster()
    async with _store(tmp_path / "store") as store:
        system = await _add(store, "system")
        cluster.apply("one", system)
        process = Roots(store, cluster)
        await process.one_pass()
        store.engine.asked.release(process._holder)
        cluster.fails = AssertionError("it asked the API server")
        roots = Roots(store, cluster, ())
        async with roots.running():
            await _collect(store)
        assert await _here(store, system) == [False]
        assert _links(store) == {}


def test_the_transition_time_moves_only_with_the_status() -> None:
    path = "/nix/store/00000000000000000000000000000002-here"
    raw: dict[str, Any] = {"metadata": {"namespace": "runners", "name": "one"}, "spec": {"storePaths": [path]}}

    def at(now: str, *valid: str) -> str:
        root = gc_roots.read_root(raw, {"runners"}, "/nix/store")
        raw["status"] = gc_roots.status_of(root, {StorePath(each) for each in valid}, set(root.links()), now)
        time: str = raw["status"]["conditions"][0]["lastTransitionTime"]
        return time

    assert [at("1"), at("2"), at("3", path), at("4", path), at("5")] == ["1", "1", "3", "3", "5"]


async def _until(reached: Callable[[], bool]) -> None:
    # Polled: the loops under test tell nobody of a pass.
    with anyio.fail_after(20):
        while not reached():
            await anyio.sleep(0.01)


@pytest.mark.asyncio
async def test_the_loops_go_on_after_a_failure_and_see_a_path_that_comes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An error that left the loop would end central. No event tells of a path that came, and the next pass is far."""
    for name in ("RETRY_SECONDS", "GAP_SECONDS", "ARRIVAL_SECONDS"):
        monkeypatch.setattr(gc_roots, name, 0.01)
    monkeypatch.setattr(gc_roots, "PASS_SECONDS", 3600.0)

    async def no_cluster() -> None:
        raise ConnectionError("no API server")

    monkeypatch.setattr("kr8s.asyncio.api", no_cluster)
    cluster = Cluster()
    async with _store(tmp_path / "a") as other, _store(tmp_path / "store") as store:
        late = await _add(other, "late")
        cluster.apply("one", late)
        cluster.fails = ConnectionError("no API server")
        cluster.status_fails = ConnectionError("no API server")
        roots = Roots(store, cluster)
        async with roots.running():
            await anyio.sleep(0.1)
            assert store.engine.gc_waits_for is not None
            cluster.fails = None
            await _until(lambda: store.engine.gc_waits_for is None)
            cluster.status_fails = None
            await anyio.sleep(0.1)
            with monkeypatch.context() as patch:

                async def away(_paths: object) -> None:
                    raise DatabaseError("the server closed the connection")

                patch.setattr(store.engine, "query_valid_paths", away)
                await anyio.sleep(0.1)
            await _add(store, "late")
            await _until(lambda: "status" in cluster.objects["runners", "one"])
            assert cluster.rooted("one") == ("True", Reason.ROOTED)
