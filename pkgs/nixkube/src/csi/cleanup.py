# SPDX-License-Identifier: Apache-2.0

import json
import shutil
from pathlib import Path

import structlog

from ..constants import CSI_GCROOTS, CSI_VOLUMES, KUBELET_PODS_PATH
from ..mountinfo import MountTable
from ..volume import detach_farm, is_mount

# In a composefs or farm volume's root: the target it is mounted at. The
# mount's source is the image, or the root's `nix` directory, never the volume
# root, so `is_mount_source` cannot see that the volume is live; whether this
# target is mounted can.
TARGET_FILE = "target"


def target_is_mounted(volume: Path, table: MountTable | None = None) -> bool:
    try:
        target = Path((volume / TARGET_FILE).read_text().strip())
    except FileNotFoundError:
        return False
    return table.is_mount(target) if table is not None else is_mount(target)


logger = structlog.get_logger("nixkube.csi")


def collect_active_volume_handles() -> set[str]:
    """
    Collect volumeHandle values from all active CSI volumes on this node.

    Scans kubelet's pod volume directories for vol_data.json files and extracts
    the volumeHandle from each. This provides a snapshot of which volumes are
    currently in use by pods. A volume kubelet just unpublished is still listed:
    its vol_data.json outlives the unpublish.
    """
    active_handles: set[str] = set()

    for vol_data_path in KUBELET_PODS_PATH.glob("*/volumes/kubernetes.io~csi/*/vol_data.json"):
        try:
            data = json.loads(vol_data_path.read_text())
            if handle := data.get("volumeHandle"):
                active_handles.add(handle)
        except (OSError, json.JSONDecodeError):
            logger.warning("vol_data_read_failed", path=str(vol_data_path), exc_info=True)

    return active_handles


def cleanup_stale_entries(active_handles: set[str]) -> None:
    """
    Remove gcroot and volume directories that are no longer in use.

    Iterates through CSI_GCROOTS and CSI_VOLUMES directories and removes any
    entries whose name (volume ID) is not in the set of active volume handles.
    Blocking: run it in a thread.

    Only an entry kubelet does not list costs a look at the mount table, and the
    table is read once for all of them.
    """
    stale_gcroots = [gcroot for gcroot in CSI_GCROOTS.iterdir() if gcroot.name not in active_handles]
    stale_volumes = [volume for volume in CSI_VOLUMES.iterdir() if volume.name not in active_handles]
    if not stale_gcroots and not stale_volumes:
        return
    try:
        table = MountTable.read()
    except OSError:
        # Unknown must not authorise a delete.
        logger.warning("mountinfo_unreadable_sweep_skipped", exc_info=True)
        return

    for gcroot in stale_gcroots:
        # A composefs or farm volume reads every file from the store path
        # itself, so its root has to outlive any short list while the mount is
        # there; a hardlink tree held its inodes and did not need this.
        if target_is_mounted(CSI_VOLUMES / gcroot.name, table):
            logger.info("stale_gcroot_still_mounted", path=str(gcroot))
            continue
        try:
            shutil.rmtree(gcroot, ignore_errors=True)
            logger.debug("removed_stale_gcroot", path=str(gcroot))
        except Exception:
            logger.warning("remove_gcroot_failed", path=str(gcroot), exc_info=True)

    for volume in stale_volumes:
        # A volume kubelet no longer lists, but the kernel still mounts,
        # belongs to a pod that is still running. `active_handles` comes
        # from reading vol_data.json files, and a kubelet that is
        # restarting can leave that answer short. The mount table cannot
        # be short: it is what the pod is actually using.
        if table.is_source(volume) or table.is_source(volume / "nix") or target_is_mounted(volume, table):
            logger.info("stale_volume_still_mounted", path=str(volume))
            continue
        try:
            detach_farm(volume)
            shutil.rmtree(volume)
            logger.debug("removed_stale_volume", path=str(volume))
        except Exception:
            logger.warning("remove_volume_failed", path=str(volume), exc_info=True)
