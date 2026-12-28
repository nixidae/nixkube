# SPDX-License-Identifier: Apache-2.0

# Node builders on the store of their host (phases/hostbuilders.py). nixidae/nixidae#2310.
{
  nixkube = {
    hostStore.enable = true;
    node.storeServer = "pynixd-daemonless";
    nodeBuilders = {
      enable = true;
      memoryFloor = 1024;
      maxJobs = 4;
      hostStore = {
        enable = true;
        # The guests' disks are small.
        minFree = 256;
        # ./build-slice.nix
        buildCgroup = "/sys/fs/cgroup/builds.slice/nixkube-builds.service";
      };
      settings.log_level = "INFO";
    };
    pynixd.controller.settings = {
      # Central builds nothing itself, so a build runs on the builder of the one node that is not cordoned.
      stores.local = {
        type = "local-socket";
        no_schedule = true;
      };
      ranking.min_free_bytes = 256 * 1024 * 1024;
    };
  };
}
