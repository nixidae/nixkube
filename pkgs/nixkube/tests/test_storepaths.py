# SPDX-License-Identifier: Apache-2.0

"""StorePaths placeholders (`src/nri/storepaths.py`), RFC-009 Proposal 6."""

from typing import Any

import pytest

from src.nri.storepaths import PathsRefused, Values, owner_patch, parse_values, substitute, substitute_container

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


def test_an_owner_is_added_once_and_names_the_version_it_read() -> None:
    read = resource(systems={})
    patch = owner_patch(read, "hello-0", "uid-0")

    assert patch == {
        "metadata": {
            "resourceVersion": "7",
            "ownerReferences": [{"apiVersion": "v1", "kind": "Pod", "name": "hello-0", "uid": "uid-0"}],
        }
    }
    read["metadata"]["ownerReferences"] = patch["metadata"]["ownerReferences"]
    assert owner_patch(read, "hello-0", "uid-0") is None


def test_values_say_whether_pods_own_the_resource() -> None:
    owned = parse_values(resource(ownedByPods=True, systems={"x86_64-linux": {}}), "x86_64-linux")

    assert owned == Values(name="hello-abc", system="x86_64-linux", paths={}, owned_by_pods=True)
