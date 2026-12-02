# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

from src.mountinfo import MountTable

MOUNTINFO = (
    "22 1 0:21 / / rw - ext4 /dev/sda1 rw\n"
    r"40 22 0:21 /var/lib/csi/volumes/csi-1/nix /pods/a\040b/mount ro - ext4 /dev/sda1 ro" + "\n"
    "41 22 0:21 /var/lib/csi/volumes/csi-2//deleted /pods/c/mount ro - ext4 /dev/sda1 ro\n"
)


def test_a_table_answers_mount_points_and_bind_sources(tmp_path: Path) -> None:
    info = tmp_path / "mountinfo"
    info.write_text(MOUNTINFO)
    table = MountTable.read(info)

    assert table.is_mount(Path("/pods/a b/mount"))
    assert not table.is_mount(Path("/pods/a"))
    assert table.is_source(Path("/var/lib/csi/volumes/csi-1/nix"))
    # A source somebody unlinked still holds its mount.
    assert table.is_source(Path("/var/lib/csi/volumes/csi-2"))
    assert not table.is_source(Path("/var/lib/csi/volumes/csi-1"))
