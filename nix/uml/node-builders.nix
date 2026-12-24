# SPDX-License-Identifier: Apache-2.0

# The builder on every node, in a guest of 4 GiB (phases/nodebuilders.py). nixidae/nixidae#1544.
{ lib, ... }:
{
  nixkube = {
    nodeBuilders = {
      enable = true;
      memoryFloor = 1024;
      maxJobs = 8;
      settings.log_level = "INFO";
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
