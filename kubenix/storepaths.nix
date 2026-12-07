# SPDX-License-Identifier: Apache-2.0

/*
  StorePaths (RFC-009 Proposal 6, a prototype): store paths for each system,
  named by key. A pod names its resource with the annotation
  `nixkube.nixidae.org/paths`, and NRI replaces `nixkube.nixidae.org/KEY` in
  its argv and env with the node's own value (`src/nri/storepaths.py`).
  `spec.init.<system>` is the root init NRI applies to the container's root
  filesystem (RFC-009 Proposal 7, `src/nri/rootinit.py`).

  The controller adds each object whose pod template names a resource to its
  ownerReferences, so the garbage collector deletes the resource with the last
  of them (`src/storepaths_controller.py`).
*/
{
  config,
  lib,
  csiPkgs,
  ekn,
  ...
}:
let
  cfg = config.nixkube;
  group = "nixkube.nixidae.org";
  name = "nixkube-storepaths";
  labels = cfg.labels // {
    "app.kubernetes.io/component" = "storepaths";
  };
  matchLabels = cfg.matchLabels // {
    "app.kubernetes.io/component" = "storepaths";
  };
  storePathPattern = "^/nix/store/[0-9a-z]{32}-[^/]+(/.*)?$";
  mode = {
    type = "string";
    pattern = "^[0-7]{3,4}$";
  };
  id = {
    type = "integer";
    format = "int64";
    minimum = 0;
    maximum = 4294967294;
  };
  # One system's root init (RFC-009 Proposal 7, `src/nri/rootinit.py`). Map keys are absolute paths in the container.
  init = {
    type = "object";
    properties = {
      mustExist = {
        type = "object";
        additionalProperties = {
          type = "object";
          properties.kind = {
            type = "string";
            enum = [
              "any"
              "dir"
              "file"
            ];
          };
        };
      };
      dirs = {
        type = "object";
        additionalProperties = {
          type = "object";
          required = [ "mode" ];
          properties = {
            inherit mode;
            uid = id;
            gid = id;
          };
        };
      };
      copies = {
        type = "object";
        additionalProperties = {
          type = "object";
          required = [ "source" ];
          properties = {
            source = {
              type = "string";
              pattern = storePathPattern;
            };
            inherit mode;
            uid = id;
            gid = id;
          };
        };
      };
      links = {
        type = "object";
        additionalProperties = {
          type = "string";
          minLength = 1;
        };
      };
    };
  };
  storeVolumeAttributes = lib.mapAttrs (
    system: pkgs: "${ekn.lib.packageRef "nixkube-storepaths-env-${system}" pkgs.nixkube-storepaths-env}"
  ) csiPkgs;
  watch = [
    "get"
    "list"
    "watch"
  ];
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
                      pattern = storePathPattern;
                    };
                  };
                };
                # A map from system to that system's root init. A map of its own: a schema cannot give the key
                # `init` a type beside the free keys of `systems.<system>`.
                init = {
                  type = "object";
                  additionalProperties = init;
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

    kubernetes.resources.none = {
      ClusterRole.${name} = {
        metadata.labels = labels;
        rules = [
          {
            apiGroups = [ group ];
            resources = [ "storepaths" ];
            verbs = watch ++ [ "patch" ];
          }
          {
            apiGroups = [ "" ];
            resources = [ "pods" ];
            verbs = watch;
          }
          {
            apiGroups = [ "apps" ];
            resources = [
              "replicasets"
              "controllerrevisions"
            ];
            verbs = watch;
          }
          {
            apiGroups = [ "batch" ];
            resources = [
              "jobs"
              "cronjobs"
            ];
            verbs = watch;
          }
        ];
      };
      ClusterRoleBinding.${name} = {
        metadata.labels = labels;
        subjects = lib.mkNamedList {
          ${name} = {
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

    kubernetes.resources.${cfg.namespace} = {
      ServiceAccount.${name}.metadata.labels = labels;
      Deployment.${name} = {
        metadata.labels = labels;
        spec = {
          # Two would add the same owners twice over; one that restarts reads
          # every object again from its watches.
          replicas = 1;
          strategy.type = "Recreate";
          selector.matchLabels = matchLabels;
          template = {
            metadata.labels = labels;
            spec = {
              serviceAccountName = name;
              containers = lib.mkNamedList {
                controller = {
                  image = cfg.images.scratch;
                  imagePullPolicy = cfg.pullPolicies.scratch;
                  command = [
                    "/nix/var/result/bin/tini"
                    "--"
                    "/nix/var/result/bin/nixkube-storepaths"
                  ];
                  env = lib.mkNamedList {
                    NAMESPACE.valueFrom.fieldRef.fieldPath = "metadata.namespace";
                    NIXKUBE_REGISTRY_PORT.value = toString cfg.nri.registry.port;
                  };
                  resources = {
                    requests = {
                      memory = "64Mi";
                      cpu = "5m";
                    };
                    limits.memory = "256Mi";
                  };
                  volumeMounts = lib.mkNamedList {
                    nix-store = {
                      mountPath = "/nix";
                      subPath = "nix";
                    };
                  };
                };
              };
              volumes = lib.mkNamedList {
                nix-store.csi = {
                  driver = "nixkube";
                  readOnly = true;
                  volumeAttributes = storeVolumeAttributes;
                };
              };
            };
          };
        };
      };
    };
  };
}
