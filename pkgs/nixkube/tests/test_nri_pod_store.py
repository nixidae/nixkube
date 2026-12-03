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
    PodStore,
    PodStoreRefused,
    outside,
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


@pytest.mark.asyncio
async def test_the_database_and_the_bind_targets_are_written_once_per_pod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second container finds the first one's store: its pynixd may already hold the database open."""
    written: list[set[Path]] = []

    async def init_database(state_dir: Path, store_paths: set[Path]) -> None:
        (state_dir / "db").mkdir(parents=True)
        written.append(store_paths)

    monkeypatch.setattr("src.nri.pod_store.init_database", init_database)
    node = tmp_path / "node-store"
    closure = [node / "aaa-dir", node / "bbb-file"]
    closure[0].mkdir(parents=True)
    closure[1].write_text("x")
    disk = tmp_path / "store-disk"
    disk.mkdir()
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid())

    assert await prepare_pod_store(store, closure)
    assert not await prepare_pod_store(store, closure)

    assert written == [set(closure)]
    assert (disk / "store/aaa-dir").is_dir()
    assert (disk / "store/bbb-file").is_file()
    assert (disk / READY).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("planted", ["var", "store"])
async def test_a_store_the_pod_wrote_first_is_refused_and_nothing_is_written_through_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    """The plugin writes the store as root, and the emptyDir is the pod's: a container that ran before can plant a
    link out of it. Nothing may be written, or chowned, through one."""

    async def init_database(state_dir: Path, store_paths: set[Path]) -> None:
        (state_dir / "db").mkdir(parents=True)

    monkeypatch.setattr("src.nri.pod_store.init_database", init_database)
    outside_dir = tmp_path / "host-etc"
    outside_dir.mkdir()
    disk = tmp_path / "store-disk"
    disk.mkdir()
    (disk / planted).symlink_to(outside_dir)
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid())

    with pytest.raises(PodStoreRefused, match="wrote its emptyDir"):
        await prepare_pod_store(store, [])

    assert list(outside_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_a_ready_store_with_a_planted_link_is_refused(tmp_path: Path) -> None:
    """A later container mounts the store the first one prepared; a link in place of `store` is refused."""
    disk = tmp_path / "store-disk"
    (disk / READY).parent.mkdir(parents=True)
    (disk / READY).touch()
    (disk / "store").symlink_to(tmp_path)
    store = PodStore(disk=disk, uid=os.getuid(), gid=os.getgid())

    with pytest.raises(PodStoreRefused, match="link"):
        await prepare_pod_store(store, [])


@pytest.mark.asyncio
async def test_a_pod_store_needs_its_emptydir_there(tmp_path: Path) -> None:
    store = PodStore(disk=tmp_path / "absent", uid=os.getuid(), gid=os.getgid())

    with pytest.raises(PodStoreRefused, match="not there"):
        await prepare_pod_store(store, [])
