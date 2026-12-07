# SPDX-License-Identifier: Apache-2.0

/**
  A StorePaths resource named by the hash of its spec, and the annotation a
  pod names it with (RFC-009 Proposal 6, a prototype; `kubenix/storepaths.nix`).

  A change to any path changes the name, so the pod template changes with it
  and the workload rolls. The old resource stays until the apply prunes it.

  # Inputs

  `name`
  : The resource's name, before the hash.

  `namespace`
  : The pods' namespace.

  `systems`
  : `{ <system> = { <KEY> = <path in the store>; }; }`. The key `result` is
    linked at /nix/var/result.

  `ownedByPods`
  : NRI adds each pod to the resource's owners.

  # Output

  `{ name, resource, annotations, placeholder }`, where `placeholder KEY` is
  the text NRI replaces in a container's argv and env.
*/
{ lib }:
{
  name,
  namespace,
  systems,
  ownedByPods ? false,
}:
let
  group = "nixkube.nixidae.org";
  spec = {
    systems = lib.mapAttrs (_: lib.mapAttrs (_: toString)) systems;
  }
  // lib.optionalAttrs ownedByPods { inherit ownedByPods; };
  hash = builtins.substring 0 10 (
    builtins.hashString "sha256" (builtins.unsafeDiscardStringContext (builtins.toJSON spec))
  );
  fullName = "${name}-${hash}";
in
{
  name = fullName;
  resource = {
    apiVersion = "${group}/v1alpha1";
    kind = "StorePaths";
    metadata = {
      name = fullName;
      inherit namespace;
    };
    inherit spec;
  };
  annotations."${group}/paths" = fullName;
  placeholder = key: "${group}/${key}";
}
