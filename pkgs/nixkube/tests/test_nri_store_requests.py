# SPDX-License-Identifier: Apache-2.0

"""A running container asks for store paths (`src/nri/store_requests.py`). nixidae/nixidae#1970."""

import json
from pathlib import Path

import pytest

from src.nri.store_requests import (
    REQUEST_ANNOTATION,
    Limits,
    RequestRefused,
    check_namespace,
    missing,
    mounted_names,
    over_limits,
    parse_request,
    requested_by,
)

HELLO = "/nix/store/" + "a" * 32 + "-hello-2.12"
BASH = "/nix/store/" + "b" * 32 + "-bash-5.3"


def test_the_annotation_names_the_one_container_that_asks() -> None:
    annotations = {REQUEST_ANNOTATION: "worker"}

    assert requested_by(annotations, "worker")
    assert not requested_by(annotations, "sidecar")
    assert not requested_by({}, "worker")


def test_a_namespace_the_node_does_not_list_is_refused() -> None:
    check_namespace("nested-dev1", {"nested-dev1"})
    with pytest.raises(RequestRefused, match="nested-dev2"):
        check_namespace("nested-dev2", {"nested-dev1"})


def test_a_namespace_pattern_admits_namespaces_made_later() -> None:
    check_namespace("nested-dev1", {"nested-*"})
    with pytest.raises(RequestRefused, match="default"):
        check_namespace("default", {"nested-*"})


def test_a_request_gives_its_paths_sorted_and_once() -> None:
    line = json.dumps({"paths": [HELLO, BASH, HELLO]}).encode()

    assert parse_request(line) == [Path(HELLO), Path(BASH)]


@pytest.mark.parametrize(
    "line",
    [
        b"not json",
        b"\xff",
        b"[]",
        json.dumps({"paths": []}).encode(),
        json.dumps({"paths": "/nix/store/x"}).encode(),
        json.dumps({"paths": ["/etc/passwd"]}).encode(),
        json.dumps({"paths": [HELLO + "/bin/hello"]}).encode(),
        json.dumps({"paths": ["/nix/store/" + "a" * 32 + "-../../etc"]}).encode(),
        json.dumps({"paths": [7]}).encode(),
    ],
)
def test_anything_but_a_list_of_store_paths_is_refused(line: bytes) -> None:
    with pytest.raises(RequestRefused):
        parse_request(line)


def test_mounted_names_are_the_mounts_directly_in_the_store() -> None:
    # Fields: id, parent, dev, root, mount point. The pod store's farm, a file inside a path, and an escape.
    mountinfo = "\n".join(
        [
            "1 0 0:1 / / rw - overlay overlay rw",
            "2 1 0:2 /pods/x/store /nix rw - ext4 /dev/vda rw",
            f"3 2 0:3 {HELLO} {HELLO} ro - ext4 /dev/vda ro",
            f"4 3 0:3 {BASH}/bin/bash {HELLO}/bin/sh ro - ext4 /dev/vda ro",
            "5 2 0:3 /nix/store/odd\\040name /nix/store/odd\\040name ro - ext4 /dev/vda ro",
        ]
    )

    assert mounted_names(mountinfo) == {Path(HELLO).name, "odd name"}


def test_missing_leaves_out_what_the_container_has() -> None:
    assert missing([Path(HELLO), Path(BASH)], {Path(HELLO).name}) == [Path(BASH)]


def test_the_limits_count_what_is_mounted_and_what_was_asked() -> None:
    limits = Limits(paths=10, nar_bytes=100)

    assert over_limits(mounted=8, adding=2, held_bytes=60, adding_bytes=40, limits=limits) is None
    assert "past this container's limit of 10" in (over_limits(9, 2, 0, 0, limits) or "")
    assert "past this container's limit of 100" in (over_limits(0, 1, 60, 41, limits) or "")
