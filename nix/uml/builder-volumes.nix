# SPDX-License-Identifier: Apache-2.0

# One disk of the node with three partitions: two for the stores of node builders (./best-effort.nix makes the
# PersistentVolumes), and one for other work on the same disk. An update of the DaemonSet needs two.
{ pkgs, ... }:
{
  # phases/besteffort.py measures the `fsync` of other work on that disk.
  vivarium.diskFlush = true;
  vivarium.disks = [
    {
      name = "shared";
      size = 9216;
    }
    {
      name = "swap";
      size = 2048;
    }
  ];
  systemd.services.builder-volumes = {
    wantedBy = [ "multi-user.target" ];
    before = [ "kubelet.service" ];
    path = [
      pkgs.util-linux
      pkgs.xfsprogs
    ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      disk=$(readlink -f /dev/disk/by-id/virtio-shared)
      [ -e "$disk"3 ] || {
        printf 'size=4G\nsize=4G\nsize=900M\n' | sfdisk -q --label gpt "$disk"
        udevadm settle
        for n in 1 2 3; do mkfs.xfs -q "$disk$n"; done
      }
      for n in 1 2; do mkdir -p /mnt/builder-$n; mount "$disk$n" /mnt/builder-$n; done
      mkdir -p /mnt/other; mount "$disk"3 /mnt/other
    '';
  };
}
