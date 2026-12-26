"""Plays a scenario in pymux, and writes the terminal session as an asciicast.

A project's ``docs/recordings/record.py`` holds its scenarios and calls :func:`main`. nixidae_recording.py
plays the asciicasts in a page. nixidae/nixidae#1977.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

PANE: Final = "demo:"


class Terminal:
    """One shell in a pymux server of its own, which no other session shares."""

    def __init__(self, directory: Path, target: Path, columns: int, rows: int) -> None:
        self._socket = directory / "pymux.sock"
        self._target = target
        self._name = target.stem
        self._size = ("-x", str(columns), "-y", str(rows))
        self._recordings = directory / "pymux" / "recordings"

    def pymux(self, *args: str) -> str:
        command = ["pymux", "-S", str(self._socket), "-f", "/dev/null", *args]
        return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout

    def open(self) -> None:
        state = f"XDG_STATE_HOME={self._socket.parent}"
        shell = "PS1='$ ' exec bash --norc --noprofile"
        server = ["env", state, "pymux", "-S", str(self._socket), "-f", "/dev/null"]
        session = ["new-session", "-d", "-s", "demo", "-c", str(self._target.parent), *self._size]
        subprocess.run([*server, *session, shell], check=True)
        self.wait(r"^\$")

    def close(self) -> None:
        self.pymux("kill-server")

    def prepare(self, command: str) -> None:
        """Run a command to its end before the recording starts."""
        self.run(f"{command}; echo ready-$((1 + 1))")
        self.wait("ready-2", timeout=900)
        self.run("clear")
        self.settle()

    def run(self, command: str) -> None:
        self.pymux("send-keys", "-t", PANE, "-l", command)
        self.pymux("send-keys", "-t", PANE, "Enter")

    def record(self) -> None:
        self.pymux("record-session", "-t", "demo", *self._size, "-F", self._name)
        time.sleep(1)

    def type(self, text: str, wpm: int = 90) -> None:
        self.pymux("type-text", "-t", PANE, "-w", str(wpm), "-S", "1", text)

    def key(self, *names: str) -> None:
        self.pymux("send-keys", "-t", PANE, *names)

    def wait(self, pattern: str, timeout: int = 60) -> None:
        self.pymux("wait-pane", "-t", PANE, "--text", pattern, "--timeout", str(timeout))

    def settle(self, seconds: int = 1) -> None:
        self.pymux("wait-pane", "-t", PANE, "--quiet", str(seconds))

    def hold(self, seconds: int) -> None:
        """Keep the screen up for a reader."""
        self.settle()
        self.pymux("record-session", "-t", "demo", "--hold", str(seconds))
        time.sleep(seconds)

    def save(self) -> None:
        self.pymux("record-session", "-t", "demo")
        self.pymux("record-export", "-F", "asciicast", self._name)
        shutil.copyfile(self._recordings / f"{self._name}.cast", self._target)


def main(directory: Path, scenarios: Mapping[str, tuple[Callable[[Terminal], None], int, int]]) -> None:
    """Record the scenarios that the command line names into *directory*, or each one.

    *scenarios* gives each one with the columns and the rows of its terminal.
    """
    parser = argparse.ArgumentParser(description="Record terminal sessions for the docs.")
    parser.add_argument("scenario", nargs="*", choices=scenarios, default=list(scenarios), help="what to record")
    for name in parser.parse_args().scenario:
        play, columns, rows = scenarios[name]
        with tempfile.TemporaryDirectory(prefix="recording-") as scratch:
            terminal = Terminal(Path(scratch), directory / f"{name}.cast", columns, rows)
            terminal.open()
            try:
                play(terminal)
                terminal.save()
            finally:
                terminal.close()
