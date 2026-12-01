# SPDX-License-Identifier: Apache-2.0

/*
  The test's settings of the build pod stores `kubenix/build-pods.nix` renders
  (phases/buildpods.py). nixidae/nixidae#1560, spike.

  The stores take only derivations that ask for the feature, so the phases'
  other builds stay on central. Central relays the pod's log, and the phase
  reads `build_one_inputs` there and central's own `build_pod_farm`: info
  events, and pynixd logs at WARNING unless told otherwise.
*/
{
  nixkube.pynixd.controller.settings.log_level = "INFO";
  nixkube.buildPods = {
    systemFeatures = [ "nixkube-podfarm" ];
    mandatoryFeatures = [ "nixkube-podfarm" ];
    deadlineSeconds = 600;
    runner = true;
    # One CPU node. `cores` is the build's `NIX_BUILD_CORES`; the limit does not set it.
    cores = 1;
    runnerResources = {
      requests.cpu = "100m";
      limits.cpu = "1";
    };
    podSettings.log_level = "INFO";
  };
}
