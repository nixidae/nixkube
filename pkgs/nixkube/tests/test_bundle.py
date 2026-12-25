# SPDX-License-Identifier: Apache-2.0

"""NixKubeBundle placeholders (`src/nri/bundle.py`), RFC-009 Proposal 6."""

from pathlib import Path
from typing import Any

import pytest

from src.nri.bundle import (
    WATCHED,
    Owner,
    PathsRefused,
    Watched,
    container_resource,
    entry_store_path,
    image_resource,
    owner_patch,
    parse_values,
    referenced,
    resource_for,
    resource_names,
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
PORT = 13337


@pytest.mark.parametrize("kind", [w.kind for w in WATCHED])
def test_each_kind_names_its_resource_in_its_pod_template(kind: str) -> None:
    watched = _watched(kind)
    obj = _nest(watched.annotations, {"nixkube.nixidae.org/paths": "hello-abc"})
    obj.setdefault("metadata", {}).update(METADATA)

    assert referenced(watched, obj, PORT) == (
        "apps",
        ("hello-abc",),
        Owner(watched.api_version, kind, "obj", "uid-obj"),
    )


def test_a_map_names_each_containers_resource_and_leaves_out_the_rest() -> None:
    value = '{"app": "hello-abc", "sidecar": "other-def"}'

    assert resource_for(value, "app") == "hello-abc"
    assert resource_for(value, "init") is None
    assert resource_for("hello-abc", "init") == "hello-abc"
    assert resource_names(value) == ("hello-abc", "other-def")


@pytest.mark.parametrize("value", ["{not json", '{"app": 3}', '{"app": ["hello-abc"]}'])
def test_an_annotation_that_is_no_map_of_names_is_refused(value: str) -> None:
    with pytest.raises(PathsRefused):
        resource_for(value, "app")


def test_the_controller_owns_every_resource_a_map_names() -> None:
    watched = _watched("ReplicaSet")
    obj = _nest(watched.annotations, {"nixkube.nixidae.org/paths": '{"a": "one", "b": "two", "c": "one"}'})
    obj.setdefault("metadata", {}).update(METADATA)

    found = referenced(watched, obj, PORT)

    assert found is not None
    assert found[1] == ("one", "two")


def test_the_init_of_the_nodes_system_is_parsed() -> None:
    values = parse_values(
        resource(
            systems={"x86_64-linux": {"result": HELLO}},
            init={
                "x86_64-linux": {
                    "dirs": {"/tmp": {"mode": "1777"}},
                    "copies": {"/etc/passwd": {"source": f"{CONFIG}"}},
                },
                "aarch64-linux": {"dirs": {"/bad": {}}},
            },
        ),
        "x86_64-linux",
    )

    assert values.init is not None
    assert [d.mode for d in values.init.dirs] == [0o1777]
    assert values.init.store_paths() == {Path(CONFIG)}


def test_a_bad_init_is_refused_as_the_resource() -> None:
    with pytest.raises(PathsRefused, match=r"init\.x86_64-linux\.dirs /tmp: mode"):
        parse_values(
            resource(systems={"x86_64-linux": {}}, init={"x86_64-linux": {"dirs": {"/tmp": {"mode": "777x"}}}}),
            "x86_64-linux",
        )


def test_a_pod_with_a_controller_leaves_it_to_the_controller() -> None:
    pod = {
        "metadata": {
            **METADATA,
            "annotations": {"nixkube.nixidae.org/paths": "hello-abc"},
            "ownerReferences": [{"kind": "ReplicaSet", "uid": "uid-rs", "controller": True}],
        }
    }

    assert referenced(_watched("Pod"), pod, PORT) is None
    # pynixd's pod controls each build pod, and does not name what the build pod names.
    by_pynixd = {"ownerReferences": [{"kind": "Pod", "uid": "uid-pynixd", "controller": True}]}
    assert referenced(_watched("Pod"), {"metadata": {**pod["metadata"], **by_pynixd}}, PORT) is not None


def test_an_object_without_the_annotation_names_nothing() -> None:
    assert referenced(_watched("ReplicaSet"), {"metadata": METADATA, "spec": {"template": {}}}, PORT) is None


@pytest.mark.parametrize(
    "image",
    [
        "localhost:13337/nkb/apps/hello-abc",
        "localhost:13337/nkb/apps/hello-abc:latest",
        "localhost:13337/nkb/apps/hello-abc@sha256:" + "0" * 64,
        "localhost:13337/nkb/apps/hello-abc:v1@sha256:" + "0" * 64,
        # The name before the kind was NixKubeBundle: a running pod keeps it.
        "localhost:13337/storepaths/apps/hello-abc",
    ],
)
def test_an_image_on_the_registry_names_a_resource(image: str) -> None:
    assert image_resource(image, PORT) == ("apps", "hello-abc")


@pytest.mark.parametrize(
    "image",
    [
        "nginx",
        "ghcr.io/nixidae/nixkube/scratch:1.0.2",
        "localhost:5000/nkb/apps/hello-abc",
        "localhost/nkb/apps/hello-abc",
        "registry.local:13337/nkb/apps/hello-abc",
        # The registry listens on both, and answers only to localhost: the image names one host.
        "127.0.0.1:13337/nkb/apps/hello-abc",
        "[::1]:13337/nkb/apps/hello-abc",
    ],
)
def test_an_image_elsewhere_names_nothing(image: str) -> None:
    assert image_resource(image, PORT) is None


@pytest.mark.parametrize(
    "image",
    [
        "localhost:13337/nkb/hello-abc",
        "localhost:13337/nkb/apps/hello-abc/extra",
        "localhost:13337/images/apps/hello-abc",
        "localhost:13337/nkb/Apps/hello-abc",
    ],
)
def test_an_image_on_the_registry_that_names_no_resource_is_refused(image: str) -> None:
    with pytest.raises(PathsRefused, match="names no NixKubeBundle"):
        image_resource(image, PORT)


IMAGE = "localhost:13337/nkb/apps/hello-abc"


def test_a_container_takes_its_resource_from_the_annotation_or_the_image() -> None:
    assert container_resource("hello-abc", "app", "nginx", "apps", PORT) == "hello-abc"
    assert container_resource(None, "app", IMAGE, "apps", PORT) == "hello-abc"
    assert container_resource("hello-abc", "app", IMAGE, "apps", PORT) == "hello-abc"
    assert container_resource('{"other": "x"}', "app", IMAGE, "apps", PORT) == "hello-abc"
    assert container_resource(None, "app", "nginx", "apps", PORT) is None


def test_a_container_named_two_ways_must_name_one_resource() -> None:
    with pytest.raises(PathsRefused, match="names NixKubeBundle other-def and"):
        container_resource("other-def", "app", IMAGE, "apps", PORT)


def test_an_image_names_a_resource_in_the_pods_namespace_only() -> None:
    with pytest.raises(PathsRefused, match="in apps, and the pod is in web"):
        container_resource(None, "app", IMAGE, "web", PORT)


@pytest.mark.parametrize("kind", [w.kind for w in WATCHED])
def test_each_kind_names_a_resource_through_its_containers_images(kind: str) -> None:
    watched = _watched(kind)
    spec = {
        "initContainers": [{"name": "init", "image": "localhost:13337/nkb/apps/init-abc:v1"}],
        "containers": [
            {"name": "app", "image": IMAGE},
            {"name": "web", "image": "nginx"},
            {"name": "away", "image": "localhost:13337/nkb/web/other-def"},
            {"name": "bad", "image": "localhost:13337/elsewhere"},
        ],
    }
    obj = _nest(watched.spec, spec)
    obj.setdefault("metadata", {}).update(METADATA)

    assert referenced(watched, obj, PORT) == (
        "apps",
        ("hello-abc", "init-abc"),
        Owner(watched.api_version, kind, "obj", "uid-obj"),
    )


def test_the_controller_owns_resources_named_both_ways() -> None:
    watched = _watched("Pod")
    obj = {
        "metadata": {**METADATA, "annotations": {"nixkube.nixidae.org/paths": "other-def"}},
        "spec": {"containers": [{"name": "app", "image": IMAGE}]},
    }

    found = referenced(watched, obj, PORT)

    assert found is not None
    assert found[1] == ("hello-abc", "other-def")


def test_an_image_on_another_port_names_nothing_to_the_controller() -> None:
    obj = {"metadata": METADATA, "spec": {"containers": [{"name": "app", "image": IMAGE}]}}

    assert referenced(_watched("Pod"), obj, 5000) is None


def test_kinds_are_named_as_a_watch_names_them() -> None:
    assert [w.resource for w in WATCHED] == [
        "pods",
        "replicasets.apps",
        "controllerrevisions.apps",
        "jobs.batch",
        "cronjobs.batch",
    ]
