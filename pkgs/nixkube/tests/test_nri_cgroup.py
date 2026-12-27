# SPDX-License-Identifier: Apache-2.0
"""Who gets a writable cgroup (`nri/cgroup.py`). The guest test's `nodebuilders` phase shows that it applies."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest

from src.nri.cgroup import (
    ALL_PODS,
    CGROUP,
    DELEGATE_ANNOTATION,
    MEMORY_FILES,
    PODS_RECLAIM,
    RECLAIM,
    SAVED_AT,
    SWAP_HOLD,
    SWAP_SAVED,
    all_pods,
    delegates,
    delegation_mounts,
    node_files,
)


def test_one_container_of_the_pod_gets_it() -> None:
    annotations = {DELEGATE_ANNOTATION: "pynixd"}
    assert delegates(annotations, "pynixd", namespace="nixkube", own_namespace="nixkube")
    assert not delegates(annotations, "sidecar", namespace="nixkube", own_namespace="nixkube")
    assert not delegates({}, "pynixd", namespace="nixkube", own_namespace="nixkube")


def test_a_pod_of_another_namespace_gets_none() -> None:
    assert not delegates({DELEGATE_ANNOTATION: "app"}, "app", namespace="default", own_namespace="nixkube")


def test_the_runtimes_mount_goes_first() -> None:
    """A second mount over the first would leave the read-only one below, and an unmount away."""
    mounts = delegation_mounts("/other", writable={})
    assert [m.destination for m in mounts] == [f"-{CGROUP}", CGROUP]


@pytest.mark.parametrize(
    ("parent", "expected"),
    [
        ("/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod1.slice", "kubepods.slice"),
        ("/kubepods/burstable/pod1", "kubepods"),
        ("/kubelet.slice/kubelet-kubepods.slice/kubelet-kubepods-pod1.slice", "kubelet.slice/kubelet-kubepods.slice"),
        ("/system.slice", None),
    ],
)
def test_the_cgroup_of_all_pods(parent: str, expected: str | None) -> None:
    assert all_pods(parent) == expected


def test_the_container_reads_the_limit_of_all_pods() -> None:
    mounts = delegation_mounts(
        "/kubepods.slice/kubepods-pod1.slice", writable={PODS_RECLAIM: f"{CGROUP}/kubepods.slice/memory.reclaim"}
    )
    added = {m.destination: m for m in mounts}
    limit = added[f"{ALL_PODS}/memory.max"]
    assert limit.source == f"{CGROUP}/kubepods.slice/memory.max"
    assert "ro" in limit.options
    assert added[PODS_RECLAIM].source == f"{CGROUP}/kubepods.slice/memory.reclaim"
    assert "rw" in added[PODS_RECLAIM].options


@pytest.fixture
def mounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each tmpfs that it mounts, with the options. The guest test mounts it for real."""
    made: list[tuple[str, str]] = []
    at = tmp_path / "swap-hold"
    monkeypatch.setattr("src.nri.cgroup.SAVED_AT", str(at))
    monkeypatch.setattr("src.nri.cgroup.SWAP_SAVED", str(at / "saved"))
    monkeypatch.setattr("src.nri.cgroup.SWAP_HOLD", SWAP_HOLD | {"/run/nixkube/node/swap-saved": str(at / "saved")})
    monkeypatch.setattr("src.nri.cgroup.is_mount", lambda path: str(path) in [one for one, _ in made])
    monkeypatch.setattr("src.nri.cgroup.mount_tmpfs", lambda path, options, _flags: made.append((str(path), options)))
    return made


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_each_file_that_it_mounts_is_there(tmp_path: Path, mounts: list[tuple[str, str]]) -> None:
    """A mount of nothing fails the container."""
    files = await node_files("/system.slice")
    assert str(tmp_path / "swap-hold/saved") in files.values()
    assert all(Path(source).exists() for source in files.values())


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_two_builders_share_one_file_with_a_limit(tmp_path: Path, mounts: list[tuple[str, str]]) -> None:
    """They lock it, so a second mount over the first would part them. nixidae/security#87."""
    async with anyio.create_task_group() as starting:
        starting.start_soon(node_files, "/system.slice")
        starting.start_soon(node_files, "/system.slice")
    ((at, options),) = mounts
    assert at == str(tmp_path / "swap-hold")
    assert "size=64k" in options.split(",")


def test_no_file_of_the_node_is_below_sys() -> None:
    """A build with many ids and the network sees the container's ``/sys`` with its submounts. nixidae/security#87."""
    parent = "/kubepods.slice/kubepods-pod1.slice"
    writable = {**SWAP_HOLD, PODS_RECLAIM: f"{CGROUP}/kubepods.slice/memory.reclaim"}
    added = [mount for mount in delegation_mounts(parent, writable=writable) if mount.type == "bind"]
    assert len(added) == len(writable) + len(MEMORY_FILES)
    assert not [mount.destination for mount in added if mount.destination.startswith("/sys")]
    assert SWAP_SAVED.startswith(f"{SAVED_AT}/")


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_the_container_frees_memory_of_pods_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mounts: list[tuple[str, str]]
) -> None:
    """From the node's own file the kernel takes page cache of its services (nixidae/nixidae#2276)."""
    (tmp_path / "memory.reclaim").touch()
    monkeypatch.setattr("src.nri.cgroup.RECLAIM", str(tmp_path / "memory.reclaim"))
    files = await node_files("/kubepods.slice/kubepods-pod1.slice")
    assert files[PODS_RECLAIM] == f"{CGROUP}/kubepods.slice/memory.reclaim"
    assert RECLAIM not in files.values()
    assert PODS_RECLAIM not in await node_files("/system.slice")
