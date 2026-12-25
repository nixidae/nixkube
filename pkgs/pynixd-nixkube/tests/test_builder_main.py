# SPDX-License-Identifier: Apache-2.0

"""A builder pod roots what it runs from: a collection deleted its libraries. nixidae/nixidae#2207."""

from pathlib import Path

import pytest

from pynixd_nixkube.builder_main import root_own_closure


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
