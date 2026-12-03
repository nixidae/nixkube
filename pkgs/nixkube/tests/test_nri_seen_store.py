# SPDX-License-Identifier: Apache-2.0

"""A container with a store of its own, and another container that sees it (`src/nri/pod_store.py`).

A build pod's build container gets the input closure alone at `/nix`, and its controller gets the same store at
`/build/nix` (pynixd/docs/design/build-pod-isolation.md)."""

import os
from pathlib import Path

import pytest

from nri import nri_pb2
from src.nri.annotations import extract_container_store_paths, extract_store_closure_paths
from src.nri.mount import open_beneath
from src.nri.pod_store import (
    CONTAINER_CLOSURE_PREFIX,
    CONTAINER_VOLUME_PREFIX,
    READY,
    SEES_PREFIX,
    STORE_VOLUME_ANNOTATION,
    PodStore,
    PodStoreRefused,
    pod_store_request,
    prepare_pod_store,
    seen_store,
)

PODS = Path("/var/lib/kubelet/pods")
UID = "0e6a3d4c-8f2b-4a51-9c3e-2d7f1b6a5e90"
DIRS = PODS / UID / "volumes/kubernetes.io~empty-dir"
INPUTS = "/nix/store/00000000000000000000000000000008-inputs"
PYNIXD = "/nix/store/00000000000000000000000000000009-pynixd"
ANNOTATIONS = {
    CONTAINER_VOLUME_PREFIX + "pynixd": "store",
    CONTAINER_CLOSURE_PREFIX + "pynixd": PYNIXD,
    CONTAINER_VOLUME_PREFIX + "build": "buildstore",
    CONTAINER_CLOSURE_PREFIX + "build": INPUTS,
    SEES_PREFIX + "pynixd": "build:/build/nix",
}


def container(name: str) -> nri_pb2.Container:
    return nri_pb2.Container(name=name, user=nri_pb2.User(uid=1000, gid=100))


def test_each_container_gets_its_own_emptydir_and_closure() -> None:
    assert pod_store_request(ANNOTATIONS, UID, container("build"), PODS) == PodStore(DIRS / "buildstore", 1000, 100)
    assert pod_store_request(ANNOTATIONS, UID, container("pynixd"), PODS) == PodStore(DIRS / "store", 1000, 100)
    assert extract_store_closure_paths(ANNOTATIONS, "build", "x86_64-linux", CONTAINER_CLOSURE_PREFIX) == {Path(INPUTS)}


def test_a_container_key_is_not_read_as_the_containers_paths() -> None:
    """`nixkube/<container>-*` keys are the container's paths; the new keys are not, so the build container
    names nothing of pynixd's."""
    request = nri_pb2.CreateContainerRequest(
        pod=nri_pb2.PodSandbox(annotations=ANNOTATIONS), container=container("build")
    )
    assert extract_container_store_paths(request, "x86_64-linux") == set()


def test_the_pod_wide_volume_and_closure_remain_the_default() -> None:
    annotations = {STORE_VOLUME_ANNOTATION: "store", "nixkube/pod": INPUTS}
    assert pod_store_request(annotations, UID, container("any"), PODS) == PodStore(DIRS / "store", 1000, 100)
    assert extract_store_closure_paths(annotations, "any", "x86_64-linux", CONTAINER_CLOSURE_PREFIX) == {Path(INPUTS)}


def test_the_controller_sees_the_build_containers_store_at_its_destination() -> None:
    seen = seen_store(ANNOTATIONS, UID, container("pynixd"), PODS)
    assert seen is not None
    assert seen.store == PodStore(DIRS / "buildstore", 1000, 100)
    assert seen.container == "build"
    assert seen.destination == Path("/build/nix")
    assert seen_store(ANNOTATIONS, UID, container("build"), PODS) is None


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("pynixd:/build/nix", "no other container"),
        ("build:build/nix", "absolute destination"),
        ("build:/build/../nix", "absolute destination"),
        ("build:/nix/x", "outside /nix"),
        ("build:/", "absolute destination"),
        ("other:/build/nix", "no store of its own"),
    ],
)
def test_a_seen_store_the_plugin_cannot_attach_safely_is_refused(value: str, why: str) -> None:
    with pytest.raises(PodStoreRefused, match=why):
        seen_store({**ANNOTATIONS, SEES_PREFIX + "pynixd": value}, UID, container("pynixd"), PODS)


@pytest.mark.asyncio
async def test_a_store_another_user_prepared_is_refused(tmp_path: Path) -> None:
    """The controller prepares the build container's store; a build container of another user could not write
    its outputs there."""
    (tmp_path / "store").mkdir()
    (tmp_path / READY).parent.mkdir(parents=True)
    (tmp_path / READY).touch()
    me = os.getuid()

    assert not await prepare_pod_store(PodStore(tmp_path, me, os.getgid()), [])
    with pytest.raises(PodStoreRefused, match="this container runs as"):
        await prepare_pod_store(PodStore(tmp_path, me + 1, os.getgid()), [])


def test_the_destination_is_made_beneath_the_root(tmp_path: Path) -> None:
    descriptor = open_beneath(tmp_path, Path("/build/nix"))
    os.close(descriptor)
    assert (tmp_path / "build/nix").is_dir()


def test_a_link_on_the_way_to_the_destination_refuses_the_attach(tmp_path: Path) -> None:
    """`/build` is the pod's own volume: a link there must not move the attach out of it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "build").symlink_to(elsewhere)

    with pytest.raises(OSError):  # noqa: PT011 -- ELOOP or ENOTDIR, by kernel
        open_beneath(root, Path("/build/nix"))
    assert not (elsewhere / "nix").exists()
