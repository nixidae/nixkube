# SPDX-License-Identifier: Apache-2.0
"""Who gets a writable cgroup (`nri/cgroup.py`). The guest test's `nodebuilders` phase shows that it applies."""

from __future__ import annotations

import pytest

from src.nri.cgroup import ALL_PODS, CGROUP, DELEGATE_ANNOTATION, all_pods, delegates, delegation_mounts


def test_one_container_of_the_pod_gets_it() -> None:
    annotations = {DELEGATE_ANNOTATION: "pynixd"}
    assert delegates(annotations, "pynixd", namespace="nixkube", own_namespace="nixkube")
    assert not delegates(annotations, "sidecar", namespace="nixkube", own_namespace="nixkube")
    assert not delegates({}, "pynixd", namespace="nixkube", own_namespace="nixkube")


def test_a_pod_of_another_namespace_gets_none() -> None:
    assert not delegates({DELEGATE_ANNOTATION: "app"}, "app", namespace="default", own_namespace="nixkube")


def test_the_runtimes_mount_goes_first() -> None:
    """A second mount over the first would leave the read-only one below, and an unmount away."""
    assert [m.destination for m in delegation_mounts("/other")] == [f"-{CGROUP}", CGROUP]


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
    added = {m.destination: m for m in delegation_mounts("/kubepods.slice/kubepods-pod1.slice")}
    limit = added[f"{ALL_PODS}/memory.max"]
    assert limit.source == f"{CGROUP}/kubepods.slice/memory.max"
    assert "ro" in limit.options
