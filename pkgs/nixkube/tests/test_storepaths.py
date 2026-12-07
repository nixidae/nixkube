# SPDX-License-Identifier: Apache-2.0

"""StorePaths placeholders (`src/nri/storepaths.py`), RFC-009 Proposal 6."""

from typing import Any

import pytest

from src.nri.storepaths import (
    WATCHED,
    Owner,
    PathsRefused,
    Watched,
    entry_store_path,
    owner_patch,
    parse_values,
    referenced,
    substitute,
    substitute_container,
)

HELLO = "/nix/store/00000000000000000000000000000001-hello"
CONFIG = "/nix/store/00000000000000000000000000000002-config.json"
OTHER = "/nix/store/00000000000000000000000000000003-hello"


def resource(**spec: Any) -> dict[str, Any]:  # Any: a resource is JSON
    return {"metadata": {"name": "hello-abc", "resourceVersion": "7"}, "spec": spec}


VALUES = parse_values(
    resource(
        systems={
            "x86_64-linux": {"HELLO": f"{HELLO}/bin/hello", "CONFIG": CONFIG, "result": HELLO},
            "aarch64-linux": {"HELLO": f"{OTHER}/bin/hello"},
        }
    ),
    "x86_64-linux",
)


def test_the_nodes_system_is_chosen() -> None:
    assert VALUES.paths["HELLO"] == f"{HELLO}/bin/hello"
    assert str(VALUES.result) == HELLO
    assert {str(p) for p in VALUES.store_paths()} == {HELLO, CONFIG}


def test_a_resource_without_the_nodes_system_is_refused() -> None:
    with pytest.raises(PathsRefused, match="no entry for riscv64-linux, only for aarch64-linux, x86_64-linux"):
        parse_values(resource(systems={"x86_64-linux": {}, "aarch64-linux": {}}), "riscv64-linux")


@pytest.mark.parametrize("value", ["/usr/bin/hello", "/nix/store/short-hello", 3])
def test_a_value_outside_the_store_is_refused(value: object) -> None:
    with pytest.raises(PathsRefused, match="not a path in the store"):
        parse_values(resource(systems={"x86_64-linux": {"HELLO": value}}), "x86_64-linux")


def test_a_placeholder_inside_a_longer_argument_is_replaced() -> None:
    assert substitute("--config=nixkube.nixidae.org/CONFIG", VALUES) == f"--config={CONFIG}"


def test_a_placeholder_the_resource_lacks_is_refused() -> None:
    with pytest.raises(PathsRefused, match="no 'MISSING' for x86_64-linux"):
        substitute("nixkube.nixidae.org/MISSING", VALUES)


def test_text_without_a_placeholder_is_left_alone() -> None:
    assert substitute("https://nixkube.nixidae.org", VALUES) == "https://nixkube.nixidae.org"


def test_the_kubelets_expansion_carries_a_placeholder_into_args() -> None:
    """`args = ["$(CONFIG)"]` with env `CONFIG=nixkube.nixidae.org/CONFIG`: the kubelet expands it before NRI."""
    changed = substitute_container(
        ["nixkube.nixidae.org/HELLO", "--config", "nixkube.nixidae.org/CONFIG"],
        ["CONFIG=nixkube.nixidae.org/CONFIG", "PATH=/bin", "EMPTY="],
        VALUES,
    )

    assert changed.args == [f"{HELLO}/bin/hello", "--config", CONFIG]
    assert changed.env == {"CONFIG": CONFIG}


def test_a_container_without_placeholders_changes_nothing() -> None:
    changed = substitute_container(["/bin/sh"], ["PATH=/bin"], VALUES)

    assert changed.args is None
    assert changed.env == {}


def test_a_csi_volume_takes_the_store_path_that_holds_its_key() -> None:
    assert entry_store_path(VALUES, "HELLO") == HELLO
    assert entry_store_path(VALUES, "result") == HELLO


def test_a_csi_volume_with_a_key_the_resource_lacks_is_refused() -> None:
    with pytest.raises(PathsRefused, match="no 'MISSING' for x86_64-linux"):
        entry_store_path(VALUES, "MISSING")


OWNER = Owner("apps/v1", "ReplicaSet", "hello-5d8f", "uid-rs")


def test_an_owner_is_added_once_and_names_the_version_it_read() -> None:
    read = resource(systems={})
    patch = owner_patch(read, OWNER)

    assert patch == {
        "metadata": {
            "resourceVersion": "7",
            "ownerReferences": [{"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "hello-5d8f", "uid": "uid-rs"}],
        }
    }
    read["metadata"]["ownerReferences"] = patch["metadata"]["ownerReferences"]
    assert owner_patch(read, OWNER) is None


def test_an_owner_keeps_the_owners_already_there() -> None:
    read = resource(systems={})
    read["metadata"]["ownerReferences"] = [{"apiVersion": "batch/v1", "kind": "Job", "name": "j", "uid": "uid-job"}]

    patch = owner_patch(read, OWNER)

    assert patch is not None
    assert [ref["uid"] for ref in patch["metadata"]["ownerReferences"]] == ["uid-job", "uid-rs"]


def _watched(kind: str) -> Watched:
    return next(w for w in WATCHED if w.kind == kind)


def _nest(path: tuple[str, ...], leaf: dict[str, Any]) -> dict[str, Any]:  # Any: JSON
    for key in reversed(path):
        leaf = {key: leaf}
    return leaf


METADATA = {"name": "obj", "namespace": "apps", "uid": "uid-obj"}


@pytest.mark.parametrize("kind", [w.kind for w in WATCHED])
def test_each_kind_names_its_resource_in_its_pod_template(kind: str) -> None:
    watched = _watched(kind)
    obj = _nest(watched.annotations, {"nixkube.nixidae.org/paths": "hello-abc"})
    obj.setdefault("metadata", {}).update(METADATA)

    assert referenced(watched, obj) == ("apps", "hello-abc", Owner(watched.api_version, kind, "obj", "uid-obj"))


def test_a_pod_with_a_controller_leaves_it_to_the_controller() -> None:
    pod = {
        "metadata": {
            **METADATA,
            "annotations": {"nixkube.nixidae.org/paths": "hello-abc"},
            "ownerReferences": [{"kind": "ReplicaSet", "uid": "uid-rs", "controller": True}],
        }
    }

    assert referenced(_watched("Pod"), pod) is None


def test_an_object_without_the_annotation_names_nothing() -> None:
    assert referenced(_watched("ReplicaSet"), {"metadata": METADATA, "spec": {"template": {}}}) is None


def test_kinds_are_named_as_a_watch_names_them() -> None:
    assert [w.resource for w in WATCHED] == [
        "pods",
        "replicasets.apps",
        "controllerrevisions.apps",
        "jobs.batch",
        "cronjobs.batch",
    ]
