# SPDX-License-Identifier: Apache-2.0

/*
  StorePaths (RFC-009 Proposal 6, a prototype): store paths for each system,
  named by key. A pod names its resource with the annotation
  `nixkube.nixidae.org/paths`, and NRI replaces `nixkube.nixidae.org/KEY` in
  its argv and env with the node's own value (`src/nri/storepaths.py`).
*/
{
  config,
  lib,
  ...
}:
let
  cfg = config.nixkube;
  group = "nixkube.nixidae.org";
  crd = {
    apiVersion = "apiextensions.k8s.io/v1";
    kind = "CustomResourceDefinition";
    metadata = {
      name = "storepaths.${group}";
      labels = cfg.labels;
    };
    spec = {
      inherit group;
      scope = "Namespaced";
      names = {
        kind = "StorePaths";
        listKind = "StorePathsList";
        plural = "storepaths";
        singular = "storepaths";
        shortNames = [ "nsp" ];
      };
      versions = [
        {
          name = "v1alpha1";
          served = true;
          storage = true;
          schema.openAPIV3Schema = {
            type = "object";
            required = [ "spec" ];
            properties.spec = {
              type = "object";
              required = [ "systems" ];
              properties = {
                # A map from system to a map from key to a path in the store.
                # The key `result` is linked at /nix/var/result.
                systems = {
                  type = "object";
                  additionalProperties = {
                    type = "object";
                    additionalProperties = {
                      type = "string";
                      pattern = "^/nix/store/[0-9a-z]{32}-[^/]+(/.*)?$";
                    };
                  };
                };
                # The garbage collector deletes the resource with the last pod
                # that used it: NRI adds each pod to its owners.
                ownedByPods = {
                  type = "boolean";
                  default = false;
                };
              };
            };
          };
        }
      ];
    };
  };
in
{
  config = lib.mkIf cfg.enable {
    kubernetes.crds = [ crd ];
  };
}
