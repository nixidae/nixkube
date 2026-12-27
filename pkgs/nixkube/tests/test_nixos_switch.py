# SPDX-License-Identifier: Apache-2.0

import json
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from src.nixos_switch import (
    HOST_STORE,
    PROFILE,
    REVERT_UNIT,
    SwitchError,
    boot,
    boot_parts_changed,
    copy_argv,
    enter_host,
    fetch,
    journal_lines,
    store_path,
    switch,
)


def test_store_path_is_the_first_component_under_the_store() -> None:
    path = Path("/nix/store/abc-nixkube-nixos-switch/bin/nixkube-nixos-switch")
    assert store_path(path) == Path("/nix/store/abc-nixkube-nixos-switch")
    with pytest.raises(ValueError):
        store_path(Path("/nix/var/result/bin/nixkube-nixos-switch"))
    with pytest.raises(ValueError):
        store_path(Path("/nix/store"))


def test_copy_goes_to_the_hosts_daemon() -> None:
    argv = copy_argv("ssh-ng://nix@pynixd", ["/nix/store/abc-system"])
    assert argv[argv.index("--from") + 1] == "ssh-ng://nix@pynixd"
    assert argv[argv.index("--to") + 1] == HOST_STORE
    assert argv[-1] == "/nix/store/abc-system"


class _Nix:
    """`nix store info` answers from the `answers`-th try on; `nix copy` exits with `copies` in turn."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, answers: list[bool], copies: list[int]) -> None:
        self.answers, self.copies, self.clock = answers, copies, 0.0
        monkeypatch.setattr("src.nixos_switch.subprocess.run", self.run)
        monkeypatch.setattr("src.nixos_switch.time.monotonic", lambda: self.clock)
        monkeypatch.setattr("src.nixos_switch.time.sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def run(self, argv: list[str], *, check: bool, **_: object) -> subprocess.CompletedProcess[str]:
        code = self.copies.pop(0) if "copy" in argv else int(not self.answers.pop(0))
        if check and code:
            raise subprocess.CalledProcessError(code, argv)
        return subprocess.CompletedProcess(argv, code)


STORE = "ssh-ng://nix@pynixd"


def test_a_copy_waits_for_a_store_that_does_not_answer_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    nix = _Nix(monkeypatch, answers=[False, False, True], copies=[0])
    fetch(STORE, ["/nix/store/abc-system"], 600)
    assert nix.copies == []


def test_a_copy_cut_by_a_restart_of_the_store_runs_again(monkeypatch: pytest.MonkeyPatch) -> None:
    nix = _Nix(monkeypatch, answers=[True, False, False, True], copies=[1, 0])
    fetch(STORE, ["/nix/store/abc-system"], 600)
    assert nix.copies == []


def test_a_copy_that_fails_while_the_store_answers_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    nix = _Nix(monkeypatch, answers=[True, True], copies=[1, 0])
    with pytest.raises(subprocess.CalledProcessError):
        fetch(STORE, ["/nix/store/abc-system"], 600)
    assert nix.copies == [0]


def test_a_store_that_never_answers_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    nix = _Nix(monkeypatch, answers=[False] * 10, copies=[0])
    with pytest.raises(SwitchError, match="did not answer for 20 s"):
        fetch(STORE, ["/nix/store/abc-system"], 20)
    assert nix.copies == [0]


def _system(root: Path, **parts: str) -> Path:
    root.mkdir()
    for part, target in parts.items():
        (root / part).symlink_to(target)
    return root


def test_only_a_changed_kernel_initrd_or_modules_needs_a_boot(tmp_path: Path) -> None:
    booted = _system(tmp_path / "booted", kernel="k1", initrd="i1", **{"kernel-modules": "m1"})
    same = _system(tmp_path / "same", kernel="k1", initrd="i1", **{"kernel-modules": "m1"})
    initrd = _system(tmp_path / "initrd", kernel="k1", initrd="i2", **{"kernel-modules": "m1"})
    assert boot_parts_changed(booted, same) == []
    assert boot_parts_changed(booted, initrd) == ["initrd"]


def test_a_part_missing_on_both_sides_is_unchanged(tmp_path: Path) -> None:
    booted = _system(tmp_path / "booted", kernel="k1")
    target = _system(tmp_path / "target", kernel="k1")
    assert boot_parts_changed(booted, target) == []
    assert boot_parts_changed(booted, _system(tmp_path / "other", kernel="k1", initrd="i1")) == ["initrd"]


def _entry(cursor: str, message: object) -> bytes:
    return json.dumps({"__CURSOR": cursor, "MESSAGE": message}).encode()


def test_journal_lines_keeps_a_partial_line_for_the_next_read() -> None:
    whole = _entry("c1", "activating the configuration...")
    rest, lines = journal_lines(whole + b"\n" + _entry("c2", "x")[:10])
    assert lines == [("c1", "activating the configuration...")]
    assert rest == _entry("c2", "x")[:10]


def test_journal_lines_decodes_a_message_journald_sent_as_bytes() -> None:
    _, lines = journal_lines(_entry("c1", list(b"caf\xc3\xa9 \xff")) + b"\n")
    assert lines == [("c1", "café �")]


def test_journal_lines_takes_an_entry_with_no_message() -> None:
    _, lines = journal_lines(_entry("c1", None) + b"\n\n")
    assert lines == [("c1", "")]


def test_entering_the_host_refuses_a_second_thread() -> None:
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait)
    thread.start()
    try:
        with pytest.raises(SwitchError, match="threads"):
            enter_host()
    finally:
        stop.set()
        thread.join()


OLD, NEW = "/nix/store/old-system", "/nix/store/new-system"
SYNC = "sync --file-system / /nix/store /nix/var/nix"
SET_PROFILE = f"nix-env --profile {PROFILE} --set {NEW}"


class _Host:
    """A host on `OLD`: each command it runs, in order. *fails* names one that does not work."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, fails: str = "", switch_exits: int = 0) -> None:
        self.ran: list[str] = []
        self.fails, self.switch_exits = fails, switch_exits
        monkeypatch.setattr("src.nixos_switch.os.readlink", lambda _path: OLD)
        monkeypatch.setattr("src.nixos_switch.run", self.run)
        monkeypatch.setattr("src.nixos_switch.realise", lambda path, _root: self.ran.append(f"realise {path}"))
        monkeypatch.setattr("src.nixos_switch.unit_active", lambda _unit: False)
        monkeypatch.setattr("src.nixos_switch.boot_parts_changed", lambda _booted, _target: [])
        monkeypatch.setattr("src.nixos_switch.follow", self.follow)

    def run(self, *argv: str) -> None:
        self.ran.append(" ".join(argv))
        if self.fails and self.ran[-1].startswith(self.fails):
            raise subprocess.CalledProcessError(1, argv)

    def follow(self, _unit: str, argv: list[str]) -> int:
        self.ran.append(" ".join(argv[-2:]))
        return self.switch_exits

    def at(self, start: str) -> int:
        return next(i for i, command in enumerate(self.ran) if command.startswith(start))


def test_a_switch_syncs_before_the_profile_and_after_the_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch)
    assert switch(NEW, "10min") == 0
    assert host.ran[1] == SYNC, "the profile can name a system that a crash loses"
    assert host.at("realise") < host.at("sync") < host.at("systemd-run") < host.at(SET_PROFILE)
    assert host.ran[-2:] == [f"{NEW}/bin/switch-to-configuration switch", SYNC]


def test_a_boot_syncs_before_the_profile_and_before_the_reboot(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch)
    assert boot(NEW) == 0
    assert host.ran[:-1] == [
        f"realise {NEW}",
        SYNC,
        SET_PROFILE,
        f"{NEW}/bin/switch-to-configuration boot",
        SYNC,
    ]
    assert host.ran[-1].endswith("systemctl reboot")


@pytest.mark.parametrize("act", [lambda: switch(NEW, "10min"), lambda: boot(NEW)], ids=["switch", "boot"])
def test_a_failed_sync_changes_nothing_on_the_host(monkeypatch: pytest.MonkeyPatch, act: Callable[[], int]) -> None:
    host = _Host(monkeypatch, fails="sync")
    with pytest.raises(subprocess.CalledProcessError):
        act()
    assert host.ran == [f"realise {NEW}", SYNC]


def test_a_failed_switch_reverts_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _Host(monkeypatch, switch_exits=1)
    assert switch(NEW, "10min") == 1
    assert host.ran[-2:] == [f"systemctl start {REVERT_UNIT}.service", f"systemctl stop {REVERT_UNIT}.timer"]
