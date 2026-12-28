# SPDX-License-Identifier: Apache-2.0

# The node's side of `nodeBuilders.hostStore.buildCgroup`, as docs/node-builders.md gives it. nixidae/nixidae#2324.
{ lib, pkgs, ... }:
{
  systemd.slices.builds.sliceConfig = {
    CPUWeight = "idle";
    IOWeight = 10;
    MemoryMax = "50%";
    MemorySwapMax = 0;
  };
  systemd.services.nixkube-builds = {
    wantedBy = [ "multi-user.target" ];
    before = [ "kubelet.service" ];
    restartIfChanged = false;
    serviceConfig = {
      Slice = "builds.slice";
      Delegate = "cpu io memory pids";
      DelegateSubgroup = "holder";
      ExecStart = "${lib.getExe' pkgs.coreutils "sleep"} infinity";
      OOMPolicy = "continue";
      Restart = "always";
      TasksMax = "infinity";
    };
  };
}
