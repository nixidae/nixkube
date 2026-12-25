# SPDX-License-Identifier: Apache-2.0

"""The store of a builder on a volume of its own (`fill_store.py`). nixidae/nixidae#2191."""

from pathlib import Path

import pytest

from pynixd_nixkube.fill_store import FILLED, fill


@pytest.fixture
def seed(tmp_path: Path) -> Path:
    seed = tmp_path / "seed"
    path = seed / "store/abc-hello"
    (path / "bin").mkdir(parents=True)
    (path / "bin/hello").write_text("hello")
    (path / "bin/hello").chmod(0o555)
    (path / "bin").chmod(0o555)
    (seed / "var").mkdir()
    (seed / "var/result").symlink_to("/nix/store/abc-hello")
    return seed


def test_a_store_starts_as_the_seed(seed: Path, tmp_path: Path) -> None:
    store = tmp_path / "volume/nix"
    assert fill(seed, store)
    copied = store / "store/abc-hello/bin/hello"
    assert (copied.read_text(), copied.stat().st_mode & 0o777) == ("hello", 0o555)
    assert copied.stat().st_mtime == (seed / "store/abc-hello/bin/hello").stat().st_mtime
    assert (store / "var/result").readlink() == Path("/nix/store/abc-hello")


def test_a_reboot_keeps_what_was_built(seed: Path, tmp_path: Path) -> None:
    store = tmp_path / "volume/nix"
    fill(seed, store)
    (store / "store/built").touch()
    assert not fill(seed, store)
    assert (store / "store/built").exists()


def test_half_a_copy_is_made_again(seed: Path, tmp_path: Path) -> None:
    store = tmp_path / "volume/nix"
    fill(seed, store)
    (store / FILLED).unlink()
    (store / "store/abc-hello/bin").chmod(0o755)
    (store / "store/abc-hello/bin/hello").unlink()
    (store / "store/abc-hello/bin").chmod(0o555)
    assert fill(seed, store)
    assert (store / "store/abc-hello/bin/hello").read_text() == "hello"
