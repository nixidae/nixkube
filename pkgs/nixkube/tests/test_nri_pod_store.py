# SPDX-License-Identifier: Apache-2.0

"""A pod's writable `/nix` over NRI, on its emptyDir (`src/nri/pod_store.py`). nixidae/nixidae#1729."""

import os
from pathlib import Path

import pytest

from nri import nri_pb2
from src.nri.annotations import extract_pod_store_paths
from src.nri.pod_store import (
    READY,
    STORE_VOLUME_ANNOTATION,
    Entry,
    PodStore,
    PodStoreRefused,
    fill,
    outside,
    placements,
    pod_store_request,
    prepare_pod_store,
)

PODS = Path("/var/lib/kubelet/pods")
UID = "0e6a3d4c-8f2b-4a51-9c3e-2d7f1b6a5e90"
USER = nri_pb2.Container(user=nri_pb2.User(uid=1000, gid=100))


def test_a_pod_without_the_annotation_gets_no_pod_store() -> None:
    assert pod_store_request({}, UID, USER, PODS) is None


def test_the_store_is_the_pods_own_emptydir_and_the_containers_user_owns_it() -> None:
    store = pod_store_request({STORE_VOLUME_ANNOTATION: "store"}, UID, USER, PODS)

    assert store == PodStore(disk=PODS / UID / "volumes/kubernetes.io~empty-dir/store", uid=1000, gid=100)


@pytest.mark.parametrize(
    ("name", "uid", "container", "why"),
    [
        ("../../etc", UID, USER, "no volume name"),
        ("store", "../x", USER, "no Kubernetes uid"),
        # proto3 reads an unset user as uid 0: the store would be root's.
        ("store", UID, nri_pb2.Container(), "gives no user"),
    ],
)
def test_a_pod_store_the_plugin_cannot_make_safely_is_refused(
    name: str, uid: str, container: nri_pb2.Container, why: str
) -> None:
    with pytest.raises(PodStoreRefused, match=why):
        pod_store_request({STORE_VOLUME_ANNOTATION: name}, uid, container, PODS)


def test_the_store_holds_the_pods_closure_and_no_containers_own_path() -> None:
    root = "/nix/store/00000000000000000000000000000008-pynixd-build-inputs"
    annotations = {
        "nixkube/pod@x86_64-linux": root,
        "nixkube/pod@aarch64-linux": "/nix/store/00000000000000000000000000000009-other",
        "nixkube/pynixd": "/nix/store/0000000000000000000000000000000a-own",
        "nixkube/pod-rw": "true",
    }

    assert extract_pod_store_paths(annotations, "x86_64-linux") == {Path(root)}
    container = {Path("/nix/store/0000000000000000000000000000000a-own"), Path(root)}
    assert outside([Path(root)], container) == [Path("/nix/store/0000000000000000000000000000000a-own")]


@pytest.fixture
def unconfined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[set[Path]]:
    """`prepare_pod_store` with a stand-in database and the writer in this process, not chrooted: chroot and
    setuid need root. The guest phase `buildpods` runs the confined writer (`_check_pod_store_race`)."""
    written: list[set[Path]] = []

    async def init_database(state_dir: Path, store_paths: set[Path]) -> None:
        (state_dir / "db").mkdir(parents=True)
        (state_dir / "db/db.sqlite").write_bytes(b"sqlite")
        written.append(store_paths)

    async def fill_as_owner(store: PodStore, staging: Path, entries: list[Entry]) -> None:
        fill(store.disk, staging, entries, store.uid, store.gid, store.result, confine=False)

    monkeypatch.setattr("src.nri.pod_store.init_database", init_database)
    monkeypatch.setattr("src.nri.pod_store.fill_as_owner", fill_as_owner)
    monkeypatch.setattr("src.nri.pod_store.STAGING", tmp_path / "staging")
    return written


@pytest.mark.asyncio
async def test_the_database_and_the_bind_targets_are_written_once_per_pod(
    tmp_path: Path, unconfined: list[set[Path]]
) -> None:
    """The second container finds the first one's store: its pynixd may already hold the database open."""
    node = tmp_path / "node-store"
    closure = [node / "aaa-dir", node / "bbb-file", node / "ccc-link"]
    closure[0].mkdir(parents=True)
    closure[1].write_text("x")
    closure[2].symlink_to("/nix/store/aaa-dir")
    disk = tmp_path / "store-disk"
    disk.mkdir()
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid())

    assert await prepare_pod_store(store, closure)
    assert not await prepare_pod_store(store, closure)

    assert unconfined == [set(closure)]
    assert (disk / "var/nix/db/db.sqlite").read_bytes() == b"sqlite"
    assert (disk / "store/aaa-dir").is_dir()
    assert (disk / "store/bbb-file").is_file()
    assert (disk / "store/ccc-link").readlink() == Path("/nix/store/aaa-dir")
    assert (disk / READY).exists()
    # The staged database goes once it is copied.
    assert list((tmp_path / "staging").iterdir()) == []
    assert not (disk / "var/result").is_symlink()


@pytest.mark.asyncio
async def test_the_pods_result_is_linked_in_its_store(tmp_path: Path, unconfined: list[set[Path]]) -> None:
    disk = tmp_path / "store-disk"
    disk.mkdir()
    result = Path("/nix/store/0000000000000000000000000000000b-env")
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid(), result=result)

    assert await prepare_pod_store(store, [])

    assert (disk / "var/result").readlink() == result


@pytest.mark.asyncio
async def test_a_marker_the_pod_faked_counts_and_nothing_is_written(
    tmp_path: Path, unconfined: list[set[Path]]
) -> None:
    """A link in place of the marker counts as made: the pod loses its own database, and the plugin writes nothing."""
    disk = tmp_path / "store-disk"
    (disk / READY).parent.mkdir(parents=True)
    (disk / READY).symlink_to(tmp_path / "nowhere")
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid())

    assert not await prepare_pod_store(store, [])
    assert unconfined == []


def test_a_path_missing_from_the_node_store_is_refused(tmp_path: Path) -> None:
    with pytest.raises(PodStoreRefused, match="not there"):
        placements([tmp_path / "0000000000000000000000000000000a-gone"])


@pytest.mark.asyncio
async def test_a_pod_store_needs_its_emptydir_there(tmp_path: Path) -> None:
    store = PodStore(disk=tmp_path / "absent", uid=os.getuid(), gid=os.getgid())

    with pytest.raises(PodStoreRefused, match="not there"):
        await prepare_pod_store(store, [])
