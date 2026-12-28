# SPDX-License-Identifier: Apache-2.0

# Node builders on the store of their host (phases/hostbuilders.py). nixidae/nixidae#2310.
{
  nixkube = {
    hostStore = {
      enable = true;
      gc.enable = true;
    };
    node = {
      storeServer = "pynixd-daemonless";
      # Any use of the disk is over this target, and age then protects no path: a pass takes all that is dead, as one on
      # a full disk does. The test starts each pass.
      pynixd.settings.stores.local = {
        gc_allow_execute = true;
        gc_max_age = 14 * 24 * 3600;
        gc_target_usage = 0.00001;
      };
    };
    nodeBuilders = {
      enable = true;
      # The control plane's guest has about 1.9 GiB available. With less than 1 GiB of room, one build runs at a time,
      # and the test needs two.
      memoryFloor = 512;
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
