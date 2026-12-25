# SPDX-License-Identifier: Apache-2.0

# The builder on every node, in a guest of 4 GiB (phases/nodebuilders.py). nixidae/nixidae#1544.
{ lib, ... }:
{
  nixkube = {
    nodeBuilders = {
      enable = true;
      memoryFloor = 1024;
      maxJobs = 8;
      settings = {
        log_level = "INFO";
        # `cp` starts at 37 % of its disk, and central's store there grows with each build. So a few builds reach the
        # first figure, and a collection never reaches the second: it takes all that is no root.
        gc_high_watermark = 0.42;
        gc_poll_interval = 5;
        stores.local.gc_target_usage = 0.3;
      };
    };
    # Central builds nothing itself, so the phase sees where each build goes.
    pynixd.controller.settings.stores.local = {
      type = "local-socket";
      no_schedule = true;
    };
    # A build pod takes any build here: what the node's builder could not hold goes there.
    buildPods.mandatoryFeatures = lib.mkForce [ ];
    # What a guest of 4 GiB has beside its control plane.
    buildPods.memoryBytes = 1024 * 1024 * 1024;
  };
}
