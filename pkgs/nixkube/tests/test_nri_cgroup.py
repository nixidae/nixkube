# SPDX-License-Identifier: Apache-2.0
"""Who gets a writable cgroup (`nri/cgroup.py`). The guest test's `nodebuilders` phase shows that it applies."""

from __future__ import annotations

from pathlib import Path

import pytest

from src.nri.cgroup import (
    ALL_PODS,
    CGROUP,
    DELEGATE_ANNOTATION,
    PODS_RECLAIM,
    RECLAIM,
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


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_each_file_that_it_mounts_is_there(tmp_path: Path) -> None:
    """A mount of nothing fails the container."""
    (tmp_path / "run").mkdir()
    files = await node_files(tmp_path, "/system.slice")
    assert SWAP_SAVED.startswith("/run/"), "a reboot must take it away"
    assert SWAP_SAVED in files.values()
    assert (tmp_path / SWAP_SAVED.lstrip("/")).exists()
    assert all(Path(source).exists() for source in files.values() if source != SWAP_SAVED)


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_the_container_frees_memory_of_pods_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """From the node's own file the kernel takes page cache of its services (nixidae/nixidae#2276)."""
    (tmp_path / "run").mkdir()
    (tmp_path / "memory.reclaim").touch()
    monkeypatch.setattr("src.nri.cgroup.RECLAIM", str(tmp_path / "memory.reclaim"))
    files = await node_files(tmp_path, "/kubepods.slice/kubepods-pod1.slice")
    assert files[PODS_RECLAIM] == f"{CGROUP}/kubepods.slice/memory.reclaim"
    assert RECLAIM not in files.values()
    assert PODS_RECLAIM not in await node_files(tmp_path, "/system.slice")
