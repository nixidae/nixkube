# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

import pytest

from src.host_check import builder_refusal
from src.host_nix_conf import DEFAULT_START_ID, HostConfigError, in_root, settings, start_id


def _nixos(root: Path, text: str) -> None:
    """The layout of a NixOS host: nix.conf is an absolute link through /etc/static into the store."""
    made = root / "nix/store/x-etc/etc/nix"
    made.mkdir(parents=True)
    (made / "nix.conf").write_text(text)
    (root / "etc/nix").mkdir(parents=True)
    (root / "etc/static").symlink_to("/nix/store/x-etc/etc")
    (root / "etc/nix/nix.conf").symlink_to("/etc/static/nix/nix.conf")


def test_the_links_of_a_nixos_host_are_the_hosts(tmp_path: Path) -> None:
    _nixos(tmp_path, "start-id = 1000000 # ours\nid-count = 65536\n")
    assert settings(tmp_path) == {"start-id": "1000000", "id-count": "65536"}
    assert start_id(tmp_path) == 1000000


def test_a_link_never_leaves_the_root(tmp_path: Path) -> None:
    (tmp_path / "up").symlink_to("../../../../etc")
    assert in_root(tmp_path, Path("/up/nix")) == tmp_path / "etc/nix"
    (tmp_path / "loop").symlink_to("/loop")
    with pytest.raises(OSError, match="symbolic links"):
        in_root(tmp_path, Path("/loop"))


def test_an_included_file_counts_and_the_last_value_wins(tmp_path: Path) -> None:
    _nixos(tmp_path, "start-id = 1\n!include absent.conf\ninclude /etc/nix/more.conf\n")
    (tmp_path / "etc/nix/more.conf").write_text("start-id = 2\n")
    assert start_id(tmp_path) == 2


def test_a_host_that_sets_nothing_has_nix_s_default(tmp_path: Path) -> None:
    assert start_id(tmp_path) == DEFAULT_START_ID
    _nixos(tmp_path, "sandbox = true\nsubstituters =\n")
    assert start_id(tmp_path) == DEFAULT_START_ID


@pytest.mark.parametrize(
    "text",
    ["start-id = many\n", "start-id\n", "include absent.conf\n", "include nix.conf\n", "start-id =\n"],
)
def test_a_value_that_is_not_known_is_never_the_default(tmp_path: Path, text: str) -> None:
    _nixos(tmp_path, text)
    with pytest.raises(HostConfigError):
        start_id(tmp_path)
    assert builder_refusal(tmp_path, DEFAULT_START_ID) is not None


def test_only_the_first_id_must_agree(tmp_path: Path) -> None:
    _nixos(tmp_path, f"start-id = {DEFAULT_START_ID}\nid-count = 65536\n")
    assert builder_refusal(tmp_path, DEFAULT_START_ID) is None
    refused = builder_refusal(tmp_path, DEFAULT_START_ID + 65536)
    assert refused is not None
    assert str(DEFAULT_START_ID) in refused
