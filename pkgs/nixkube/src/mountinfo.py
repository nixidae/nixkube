# SPDX-License-Identifier: Apache-2.0

"""Reading /proc/<pid>/mountinfo."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_ESCAPE = re.compile(r"\\([0-7]{3})")

SELF = Path("/proc/self/mountinfo")


def unescape(field: str) -> str:
    """A path field: the kernel writes space, tab, newline and backslash as
    octal escapes."""
    if "\\" not in field:
        return field
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 8)), field)


@dataclass(frozen=True, slots=True)
class MountTable:
    """One read of a mount table, for a caller that asks about many paths.

    A CSI node with ~60 farm volumes holds ~60k mounts (sg1, issue #1829). One read per question made a sweep
    over the volumes cost 0.9 s of Python, once per unpublish."""

    points: frozenset[str]
    """Where each mount is mounted."""

    roots: frozenset[str]
    """Each mount's root inside its filesystem: a bind mount's source directory. "//deleted" is stripped, so a
    source somebody unlinked still counts."""

    @classmethod
    def parse(cls, text: str) -> MountTable:
        points: set[str] = set()
        roots: set[str] = set()
        for line in text.splitlines():
            fields = line.split(" ", 5)
            if len(fields) >= 5:
                roots.add(unescape(fields[3].removesuffix("//deleted")))
                points.add(unescape(fields[4]))
        return cls(frozenset(points), frozenset(roots))

    @classmethod
    def read(cls, mountinfo: Path = SELF) -> MountTable:
        return cls.parse(mountinfo.read_text())

    def is_mount(self, path: Path) -> bool:
        return str(path.resolve()) in self.points

    def is_source(self, path: Path) -> bool:
        return str(path.resolve()) in self.roots
