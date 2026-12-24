# SPDX-License-Identifier: Apache-2.0
"""Who gets a writable cgroup (`nri/cgroup.py`). The guest test's `nodebuilders` phase shows that it applies."""

from __future__ import annotations

from src.nri.cgroup import CGROUP, DELEGATE_ANNOTATION, delegates, delegation_mounts


def test_one_container_of_the_pod_gets_it() -> None:
    annotations = {DELEGATE_ANNOTATION: "pynixd"}
    assert delegates(annotations, "pynixd", namespace="nixkube", own_namespace="nixkube")
    assert not delegates(annotations, "sidecar", namespace="nixkube", own_namespace="nixkube")
    assert not delegates({}, "pynixd", namespace="nixkube", own_namespace="nixkube")


def test_a_pod_of_another_namespace_gets_none() -> None:
    assert not delegates({DELEGATE_ANNOTATION: "app"}, "app", namespace="default", own_namespace="nixkube")


def test_the_runtimes_mount_goes_first() -> None:
    """A second mount over the first would leave the read-only one below, and an unmount away."""
    assert [m.destination for m in delegation_mounts()] == [f"-{CGROUP}", CGROUP]
