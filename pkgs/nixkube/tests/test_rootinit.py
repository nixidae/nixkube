# SPDX-License-Identifier: Apache-2.0

"""Root init (`src/nri/rootinit.py`), RFC-009 Proposal 7. The executor runs here against a directory as the test's
own user, mapped as the container's root; the mount and user-namespace cases run in the UML node test."""

import os
import stat
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from src.nri.rootinit import IdMap, Init, InitRefused, apply, check_user, parse_id_map, parse_init, plan

PASSWD = "/nix/store/00000000000000000000000000000001-root/etc/passwd"
BASH = "/nix/store/00000000000000000000000000000002-bash/bin/bash"
PASSWD_TEXT = b"root:x:0:0::/root:/bin/sh\napp:x:1000:1000::/home/app:/bin/sh\n"

# The test's own ids stand for the container's root, as a user namespace maps them.
ME = IdMap(((0, os.getuid(), 1), (1000, os.getuid(), 1)))
MY_GROUP = IdMap(((0, os.getgid(), 1), (1000, os.getgid(), 1)))


def init(**spec: Any) -> Init:  # Any: the resource is JSON
    return parse_init(spec, "init")


def run(root: Path, **spec: Any) -> None:  # Any: JSON
    apply(plan(init(**spec), ME, MY_GROUP, {PASSWD: PASSWD_TEXT}), root)


def test_dirs_are_made_parents_first_with_their_mode_past_the_umask(tmp_path: Path) -> None:
    run(tmp_path, dirs={"/var/tmp": {"mode": "1777"}, "/var": {"mode": "0755"}, "/home/app": {"mode": "0700"}})

    assert stat.S_IMODE((tmp_path / "var/tmp").stat().st_mode) == 0o1777
    assert stat.S_IMODE((tmp_path / "home").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "home/app").stat().st_mode) == 0o700
    assert (tmp_path / "home/app").stat().st_uid == os.getuid()


def test_an_existing_dir_gets_the_mode_asked_and_keeps_an_owner_not_asked(tmp_path: Path) -> None:
    (tmp_path / "tmp").mkdir(mode=0o755)

    run(tmp_path, dirs={"/tmp": {"mode": "1777"}})

    assert stat.S_IMODE((tmp_path / "tmp").stat().st_mode) == 0o1777


def test_a_copy_replaces_a_link_and_does_not_write_through_it(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.write_text("node file\n")
    root = tmp_path / "root"
    (root / "etc").mkdir(parents=True)
    (root / "etc/passwd").symlink_to(outside)

    run(root, copies={"/etc/passwd": {"source": PASSWD, "mode": "0644"}})

    assert outside.read_text() == "node file\n"
    assert not (root / "etc/passwd").is_symlink()
    assert (root / "etc/passwd").read_bytes() == PASSWD_TEXT
    assert stat.S_IMODE((root / "etc/passwd").stat().st_mode) == 0o644
    assert [p.name for p in (root / "etc").iterdir()] == ["passwd"]


def test_a_link_in_the_path_refuses_the_step(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "etc").symlink_to(elsewhere)

    with pytest.raises(InitRefused, match="/etc is reached through a link"):
        run(root, copies={"/etc/passwd": {"source": PASSWD}})
    assert list(elsewhere.iterdir()) == []


def test_links_are_made_and_one_already_there_passes_only_with_the_same_target(tmp_path: Path) -> None:
    run(tmp_path, links={"/bin/sh": BASH})
    run(tmp_path, links={"/bin/sh": BASH})

    assert os.readlink(tmp_path / "bin/sh") == BASH
    with pytest.raises(InitRefused, match=r"links to .*-bash/bin/bash, not /bin/dash"):
        run(tmp_path, links={"/bin/sh": "/bin/dash"})
    (tmp_path / "bin/env").write_text("")
    with pytest.raises(InitRefused, match="/bin/env is there and is not a link"):
        run(tmp_path, links={"/bin/env": BASH})


def test_must_exist_checks_the_kind(tmp_path: Path) -> None:
    (tmp_path / "data").write_text("")

    with pytest.raises(InitRefused, match="/data must be a dir"):
        run(tmp_path, mustExist={"/data": {"kind": "dir"}})
    with pytest.raises(InitRefused, match="/missing does not exist"):
        run(tmp_path, mustExist={"/missing": {}})
    run(tmp_path, mustExist={"/data": {"kind": "file"}})


def test_an_id_outside_the_containers_maps_is_refused_before_anything_changes(tmp_path: Path) -> None:
    with pytest.raises(InitRefused, match="uid 5000 is outside"):
        plan(init(dirs={"/a": {"mode": "0755"}, "/b": {"mode": "0755", "uid": 5000}}), ME, MY_GROUP, {})
    assert list(tmp_path.iterdir()) == []


def test_the_maps_translate_each_range() -> None:
    maps = parse_id_map("         0     100000      65536\n     65536       2000          1\n")

    assert maps.to_host(0) == 100000
    assert maps.to_host(1000) == 101000
    assert maps.to_host(65536) == 2000
    assert maps.to_host(65537) is None


def test_the_containers_uid_must_be_in_the_copied_passwd() -> None:
    copied = init(copies={"/etc/passwd": {"source": PASSWD}})

    check_user(copied, {PASSWD: PASSWD_TEXT}, 1000)
    with pytest.raises(InitRefused, match="runs as uid 1001"):
        check_user(copied, {PASSWD: PASSWD_TEXT}, 1001)
    check_user(init(), {}, 1001)


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        ({"dirs": {"tmp": {"mode": "1777"}}}, "not an absolute path"),
        ({"dirs": {"/a/../etc": {"mode": "0755"}}}, "not a normal path"),
        ({"dirs": {"/a/": {"mode": "0755"}}}, "not a normal path"),
        ({"dirs": {"/a": {}}}, "mode None"),
        ({"dirs": {"/a": {"mode": "0755", "uid": -1}}}, "not a user or group id"),
        ({"copies": {"/etc/passwd": {"source": "/etc/passwd"}}}, "not a path in the store"),
        ({"copies": {"/a": {"source": PASSWD}}, "links": {"/a": BASH}}, "more than one step"),
        ({"mustExist": {"/a": {"kind": "socket"}}}, "kind 'socket'"),
        ({"run": {}}, "unknown keys: run"),
    ],
)
def test_a_bad_init_is_refused(spec: dict[str, Any], message: str) -> None:  # Any: JSON
    with pytest.raises(InitRefused, match=message):
        parse_init(spec, "init")


def test_a_path_of_the_init_is_a_pure_path() -> None:
    assert init(links={"/bin/sh": BASH}).links == ((PurePosixPath("/bin/sh"), BASH),)
