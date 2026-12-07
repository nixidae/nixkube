# SPDX-License-Identifier: Apache-2.0

{ lib, sources, ... }:
{
  # A caller that imports nixkube from an umbrella passes that umbrella's
  # sources, so pynixd and the rest move with its lock. This repository's
  # own lock only answers when nobody did (#79).
  _module.args.sources = lib.mkDefault (import ../nix/sources.nix);

  # Helpers for the modules that render workloads next to nixkube: whoever
  # imports nixkube gets them, enabled or not, so a component can name them
  # unconditionally. `storePaths`: ../nix/storepaths.nix; `rootInit`:
  # ../nix/rootinit.nix.
  _module.args.nixkubeLib = {
    storePaths = import ../nix/storepaths.nix { inherit lib; };
    rootInit = import ../nix/rootinit.nix {
      inherit lib;
      inherit (sources) dinix;
    };
  };

  imports = [
    ./options.nix
    ./assertions.nix
    ./namespace.nix
    ./daemonset.nix
    ./csidriver.nix
    ./build-pods.nix
    ./config.nix
    ./pynixd.nix
    ./nixos-host.nix
    ./nixos-rollout.nix
    ./storepaths.nix

    ./rbac.nix
    ./undeploy.nix
    ./secret.nix
  ];
}
