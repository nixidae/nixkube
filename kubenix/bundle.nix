# SPDX-License-Identifier: Apache-2.0

/*
  NixKubeBundle (RFC-009 Proposal 6, a prototype): store paths for each system,
  named by key. A pod names its resource with the annotation
  `nixkube.nixidae.org/paths`, and NRI replaces `nixkube.nixidae.org/KEY` in
  its argv and env with the node's own value (`src/nri/bundle.py`).
  `spec.init.<system>` is the root init NRI applies to the container's root
  filesystem (RFC-009 Proposal 7, `src/nri/rootinit.py`).

  The controller adds each object whose pod template names a resource to its
  ownerReferences, so the garbage collector deletes the resource with the last
  of them (`src/bundle_controller.py`).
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
  name = "nixkube-bundles";
  labels = cfg.labels // {
    "app.kubernetes.io/component" = "bundles";
  };
  matchLabels = cfg.matchLabels // {
    "app.kubernetes.io/component" = "bundles";
  };
  loggingHash = builtins.hashString "sha256" (builtins.toJSON cfg.loggingConfig);
  storePathPattern = "^/nix/store/[0-9a-z]{32}-[^/]+(/.*)?$";
  strings = {
    type = "array";
    items.type = "string";
  };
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
    system: pkgs: "${ekn.lib.packageRef "nixkube-bundles-env-${system}" pkgs.nixkube-bundles-env}"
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
      name = "nixkubebundles.${group}";
      inherit (cfg) labels;
    };
    spec = {
      inherit group;
      scope = "Namespaced";
      names = {
        kind = "NixKubeBundle";
        listKind = "NixKubeBundleList";
        plural = "nixkubebundles";
        singular = "nixkubebundle";
        shortNames = [ "nkb" ];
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
                # What the container runs, as an OCI image config holds it
                # (nixidae/nixidae#1883). Strings may hold placeholders.
                config = {
                  type = "object";
                  properties = {
                    entrypoint = strings;
                    cmd = strings;
                    env = {
                      type = "object";
                      additionalProperties.type = "string";
                    };
                    user = {
                      type = "object";
                      required = [
                        "uid"
                        "gid"
                      ];
                      properties = {
                        uid = id;
                        gid = id;
                      };
                    };
                    workingDir = {
                      type = "string";
                      pattern = "^/";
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
  config = lib.mkIf cfg.enable {
    kubernetes.crds = [ crd ];

    kubernetes.resources.none = {
      ClusterRole.${name} = {
        metadata.labels = labels;
        rules = [
          {
            apiGroups = [ group ];
            resources = [ "nixkubebundles" ];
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
        # Name the store paths, do not depend on them: its `nix-store` volume
        # carries a `nixkube-bundles-env` per enabled system, and keeping
        # their context makes a render on x86_64 build the aarch64 one, which
        # `buildEnv` refuses to fetch. See the pynixd builder template.
        metadata.annotations."nixkube/discard" = "true";
        spec = {
          # Two would add the same owners twice over; one that restarts reads
          # every object again from its watches.
          replicas = 1;
          strategy.type = "Recreate";
          selector.matchLabels = matchLabels;
          template = {
            metadata.labels = labels;
            # The controller reads the file at its start alone.
            metadata.annotations.configHash = loggingHash;
            spec = {
              serviceAccountName = name;
              containers = lib.mkNamedList {
                controller = {
                  image = cfg.images.scratch;
                  imagePullPolicy = cfg.pullPolicies.scratch;
                  command = [
                    "/nix/var/result/bin/tini"
                    "--"
                    "/nix/var/result/bin/nixkube-bundles"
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
                    nix-config.mountPath = "/etc/nix";
                  };
                };
              };
              volumes = lib.mkNamedList {
                nix-store.csi = {
                  driver = "nixkube";
                  readOnly = true;
                  volumeAttributes = storeVolumeAttributes;
                };
                nix-config.configMap.name = "nix-node";
              };
            };
          };
        };
      };
    };
  };
}
