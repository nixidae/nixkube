# SPDX-License-Identifier: Apache-2.0

/**
  ./settings-check.nix on nixkube's own manifests: pynixd takes the settings of every pod they start, the check
  is in the manifest's string context and not in its text, and it refuses a misspelt setting in every option
  that writes one.
*/
{
  lib,
  pkgs,
  kubenixInstance,
}:
let
  builders.nixkube = {
    pynixd.enable = true;
    # nixkube's own, and shared with the builders: no pod's pynixd may see it.
    pynixd.settings.builder-max = 1;
    nodeBuilders.enable = true;
    buildPods.builds = true;
    node.storeServer = "pynixd-daemonless";
  };
  instances = {
    inherit builders;
    pair = {
      imports = [ ../docs/guides/high-availability.nix ];
      nixkube.buildPods.builds = true;
    };
    host.nixkube = {
      hostStore.enable = true;
      hostStore.gc.enable = true;
      node.storeServer = "pynixd-daemonless";
    };
  };
  config = module: (kubenixInstance { inherit module; }).config;

  /**
    The checks that the manifest of *module* needs, by name. A check that the manifest does not need is an error.
  */
  checksIn =
    module:
    let
      inherit (config module) kubernetes nixkube;
      ofObject =
        object:
        let
          needed = builtins.getContext (builtins.toJSON object);
        in
        map (
          check:
          assert lib.assertMsg (
            needed ? ${builtins.unsafeDiscardStringContext check.drvPath}
          ) "${object.kind} ${object.metadata.name} does not need its settings check";
          check
        ) (nixkube.settingsChecksOf object);
    in
    lib.groupBy (check: check.name) (lib.concatMap ofObject kubernetes.generated);

  found = lib.mapAttrs (_: checksIn) instances;

  # With no settings to check, the check of central is an error.
  withoutSettings = builtins.tryEval (
    (config builders).nixkube.settingsChecksOf {
      kind = "StatefulSet";
      metadata = {
        name = "pynixd";
        namespace = "nixkube";
      };
    }
  );

  text =
    module: builtins.unsafeDiscardStringContext (builtins.toJSON (config module).kubernetes.generated);

  # A misspelt setting in each option, and the workload whose check refuses it.
  misspelt = {
    central = {
      module.nixkube.pynixd.controller.settings.stores.local.misspelt = 1;
      workload = "StatefulSet pynixd";
    };
    shared = {
      module.nixkube.pynixd.settings.misspelt = 1;
      workload = "ConfigMap builder-config";
    };
    builder = {
      module.nixkube.pynixd.builder.settings.misspelt = 1;
      workload = "ConfigMap builder-config";
    };
    nodeBuilder = {
      module.nixkube.nodeBuilders.settings.stores.local.pressure.misspelt = 1;
      workload = "DaemonSet nixkube-node-builder";
    };
    buildPod = {
      module.nixkube.buildPods.podSettings.misspelt = 1;
      workload = "StatefulSet pynixd";
    };
    node = {
      module.nixkube.node.pynixd.settings.misspelt = 1;
      workload = "ConfigMap nix-node";
    };
  };
  refusals = lib.mapAttrs (
    _:
    { module, workload }:
    pkgs.testers.testBuildFailure (
      lib.head
        (checksIn {
          imports = [
            builders
            module
          ];
        })."pynixd-settings-of-${lib.replaceStrings [ " " ] [ "-" ] workload}"
    )
  ) misspelt;
in
assert
  lib.attrNames found.builders == [
    "pynixd-settings-of-ConfigMap-builder-config"
    "pynixd-settings-of-ConfigMap-nix-node"
    "pynixd-settings-of-DaemonSet-nixkube-node-builder"
    "pynixd-settings-of-StatefulSet-pynixd"
  ];
assert found.pair ? pynixd-settings-of-StatefulSet-pynixd;
assert !withoutSettings.success;
# `pynixd.json` and `pynixd-host.json`.
assert lib.length found.host.pynixd-settings-of-ConfigMap-nix-node == 2;
# The settings and the file of at least one build pod.
assert lib.length (lib.head found.builders.pynixd-settings-of-StatefulSet-pynixd).files > 1;
assert
  text builders == text {
    imports = [ builders ];
    nixkube.checkPynixdSettings = false;
  };
pkgs.runCommand "pynixd-takes-every-setting"
  {
    taken = lib.concatMap (checks: lib.concatLists (lib.attrValues checks)) (lib.attrValues found);
  }
  (
    lib.concatStrings (
      lib.mapAttrsToList (name: refused: ''
        echo ${name}
        cat ${refused}/testBuildFailure.log
        grep --quiet 'misspelt' ${refused}/testBuildFailure.log
        grep --quiet 'pynixd refuses the settings of ${misspelt.${name}.workload}\.' ${refused}/testBuildFailure.log
      '') refusals
    )
    + "touch $out\n"
  )
