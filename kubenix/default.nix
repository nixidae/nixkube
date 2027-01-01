# SPDX-License-Identifier: Apache-2.0

{ lib, sources, ... }:
{
  # A caller that imports nixkube from an umbrella passes that umbrella's
  # sources, so pynixd and the rest move with its lock. This repository's
  # own lock only answers when nobody did (#79).
  _module.args.sources = lib.mkDefault (import ../nix/sources.nix);

  # Helpers for the modules that render workloads next to nixkube: whoever
  # imports nixkube gets them, enabled or not, so a component can name them
  # unconditionally. `bundle`: ../nix/bundle.nix; `rootInit`:
  # ../nix/rootinit.nix; `podConfig`: ../nix/pod-config.nix.
  _module.args.nixkubeLib = {
    bundle = import ../nix/bundle.nix { inherit lib sources; };
    podConfig = import ../nix/pod-config.nix { inherit lib; };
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
    ./gc-roots.nix
    ./node-builders.nix
    ./nixos-host.nix
    ./nixos-rollout.nix
    ./bundle.nix

    ./rbac.nix
    ./undeploy.nix
    ./secret.nix
  ];
}
