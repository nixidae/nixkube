# SPDX-License-Identifier: Apache-2.0

"""A builder pod roots what it runs from: a collection deleted its libraries. nixidae/nixidae#2207."""

from pathlib import Path

import pytest

from pynixd_nixkube.builder_main import remove_left_builds, root_own_closure


def test_the_pod_s_own_closure_is_a_root_also_after_an_update(tmp_path: Path) -> None:
    result = tmp_path / "var/result"
    result.parent.mkdir()
    for name in ("one", "two"):
        result.unlink(missing_ok=True)
        result.symlink_to(f"/nix/store/{name}")
        root_own_closure(tmp_path)
        assert [root.readlink() for root in (tmp_path / "var/nix/gcroots").iterdir()] == [Path(f"/nix/store/{name}")]


def test_a_pod_that_cannot_root_it_does_not_start(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        root_own_closure(tmp_path)


def test_a_start_deletes_what_a_killed_container_left(tmp_path: Path) -> None:
    """A build's directories can be read-only, and its links can point out of the volume. nixidae/nixidae#2310."""
    outside = tmp_path / "host"
    outside.mkdir()
    (outside / "file").touch()
    volume = tmp_path / "build"
    closed = volume / "nix/nix-1-1/build/closed"
    closed.mkdir(parents=True)
    (closed / "file").touch()
    (closed / "out").symlink_to(outside)
    closed.chmod(0o500)
    (volume / "lost+found").mkdir()

    for _start in range(2):
        remove_left_builds(volume)
        assert [entry.name for entry in volume.iterdir()] == ["lost+found"]
    assert (outside / "file").exists()
