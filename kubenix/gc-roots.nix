# SPDX-License-Identifier: Apache-2.0

/*
  PynixdGCRoot (#1223): an object that names store paths, which pynixd then
  keeps with their closures. `pynixd_nixkube/gc_roots.py` in the pynixd pod
  reads the objects; pynixd's docs/design/kubernetes-gc-roots.md is the
  design.
*/
{ config, lib, ... }:
let
  cfg = config.nixkube;
  enabled = cfg.enable && cfg.pynixd.enable;
  group = "nixkube.nixidae.org";
  plural = "pynixdgcroots";
  name = "nixkube-gc-roots";
  labels = cfg.labels // {
    "app.kubernetes.io/component" = "pynixd";
  };
  minFree = toString (cfg.pynixd.controller.nixConfig.settings.min-free or 0);

  crd = {
    apiVersion = "apiextensions.k8s.io/v1";
    kind = "CustomResourceDefinition";
    metadata = {
      name = "${plural}.${group}";
      inherit labels;
      # Kubernetes deletes every object of a kind that goes, and they are the
      # only record of what their writers need.
      annotations."kappy.dev/no-prune" = "true";
    };
    spec = {
      inherit group;
      scope = "Namespaced";
      names = {
        kind = "PynixdGCRoot";
        listKind = "PynixdGCRootList";
        inherit plural;
        singular = "pynixdgcroot";
      };
      versions = [
        {
          name = "v1alpha1";
          served = true;
          storage = true;
          subresources.status = { };
          additionalPrinterColumns = [
            {
              name = "Rooted";
              type = "string";
              jsonPath = ".status.conditions[?(@.type=='Rooted')].status";
            }
            {
              name = "Reason";
              type = "string";
              jsonPath = ".status.conditions[?(@.type=='Rooted')].reason";
            }
            {
              name = "Age";
              type = "date";
              jsonPath = ".metadata.creationTimestamp";
            }
          ];
          schema.openAPIV3Schema = {
            type = "object";
            required = [ "spec" ];
            properties = {
              spec = {
                type = "object";
                required = [ "storePaths" ];
                properties.storePaths = {
                  description = "Full store paths. pynixd keeps each with its closure, and holds one that is not in the store yet from the moment it comes. The list is what its last writer sent.";
                  type = "array";
                  # As a set, the lists of two writers merge, and a path that
                  # one of them forgot stays.
                  "x-kubernetes-list-type" = "atomic";
                  minItems = 1;
                  maxItems = 64;
                  items = {
                    type = "string";
                    maxLength = 255;
                    # Nix's base 32 has no e, o, t or u.
                    pattern = "^/nix/store/[0-9a-df-np-sv-z]{32}-[0-9a-zA-Z+._?=-]{1,211}$";
                  };
                };
              };
              status = {
                type = "object";
                properties = {
                  missing = {
                    description = "The paths that are not in the store.";
                    type = "array";
                    "x-kubernetes-list-type" = "atomic";
                    items.type = "string";
                  };
                  conditions = {
                    type = "array";
                    "x-kubernetes-list-type" = "map";
                    "x-kubernetes-list-map-keys" = [ "type" ];
                    items = {
                      type = "object";
                      required = [
                        "type"
                        "status"
                        "reason"
                        "message"
                        "lastTransitionTime"
                      ];
                      properties = {
                        type.type = "string";
                        status = {
                          type = "string";
                          enum = [
                            "True"
                            "False"
                            "Unknown"
                          ];
                        };
                        reason.type = "string";
                        message.type = "string";
                        observedGeneration = {
                          type = "integer";
                          format = "int64";
                        };
                        lastTransitionTime = {
                          type = "string";
                          format = "date-time";
                        };
                      };
                    };
                  };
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
  options.nixkube.pynixd.gcRoots.namespaces = lib.mkOption {
    description = ''
      The namespaces whose `PynixdGCRoot` objects hold store paths in
      pynixd. Who may write such an object there can keep as much of
      pynixd's disk as they like, and no collection frees it.

      A namespace that you take out of the list loses its roots at the
      next start of pynixd. With an empty list pynixd reads no object, so
      the objects keep the status that they had.
    '';
    type = lib.types.listOf (lib.types.strMatching "[a-z0-9]([-a-z0-9]*[a-z0-9])?");
    default = [ ];
    example = [ "runners" ];
  };

  config = lib.mkIf enabled {
    assertions = [
      {
        assertion =
          cfg.pynixd.gcRoots.namespaces == [ ]
          || (minFree == "0" && !lib.hasInfix "min-free" cfg.pynixd.controller.nixConfig.extraOptions);
        message = "nixkube.pynixd.gcRoots.namespaces and min-free in nixkube.pynixd.controller.nixConfig (settings or extraOptions) do not go together: the pod's init container runs Nix on pynixd's store before pynixd has read the PynixdGCRoot objects, and with min-free that Nix deletes what only they name. Set a limit with gc_high_watermark in nixkube.pynixd.controller.settings instead.";
      }
    ];

    # Also with no namespaces: a kind that goes takes its objects along.
    kubernetes.crds = [ crd ];

    kubernetes.resources.none = lib.mkIf (cfg.pynixd.gcRoots.namespaces != [ ]) {
      # Every namespace, and the pod looks at those that count. With a Role in
      # each, one deleted namespace would fail the list, and pynixd collects
      # nothing before it has a whole one.
      ClusterRole.${name} = {
        metadata.labels = labels;
        rules = [
          {
            apiGroups = [ group ];
            resources = [ plural ];
            verbs = [
              "get"
              "list"
              "watch"
            ];
          }
          {
            apiGroups = [ group ];
            resources = [ "${plural}/status" ];
            verbs = [ "patch" ];
          }
        ];
      };
      ClusterRoleBinding.${name} = {
        metadata.labels = labels;
        subjects = lib.mkNamedList {
          nixkube = {
            kind = "ServiceAccount";
            inherit (cfg) namespace;
          };
        };
        roleRef = {
          kind = "ClusterRole";
          inherit name;
          apiGroup = "rbac.authorization.k8s.io";
        };
      };
    };
  };
}
