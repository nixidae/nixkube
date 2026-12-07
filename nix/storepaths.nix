# SPDX-License-Identifier: Apache-2.0

/**
  A StorePaths resource named by the hash of its spec, and the annotation a
  pod names it with (RFC-009 Proposal 6, a prototype; `kubenix/storepaths.nix`).
  Modules reach it as the module argument `nixkubeLib.storePaths`.

  A change to any path changes the name, so the pod template changes with it
  and the workload rolls. nixkube's StorePaths controller makes each
  ReplicaSet, ControllerRevision, Job, CronJob and bare Pod that names the
  resource one of its owners, so the old resource stays while a rollback can
  still need it, and the deploy does not prune it.

  # Inputs

  `name`
  : The resource's name, before the hash.

  `namespace`
  : The pods' namespace.

  `systems`
  : `{ <system> = { <KEY> = <path in the store>; }; }`. The key `result` is
    linked at /nix/var/result.

  `init`
  : Optional. `{ <system> = { mustExist; dirs; copies; links; }; }`, the root
    init NRI applies to each container that takes the resource (RFC-009
    Proposal 7). dinix's `rootInit` module renders it.

  # Output

  `{ name, resource, annotations, placeholder }`, where `placeholder KEY` is
  the text NRI replaces in a container's argv and env.
*/
{ lib }:
{
  name,
  namespace,
  systems,
  init ? { },
}:
let
  group = "nixkube.nixidae.org";
  spec = {
    systems = lib.mapAttrs (_: lib.mapAttrs (_: toString)) systems;
  }
  // lib.optionalAttrs (init != { }) { inherit init; };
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
