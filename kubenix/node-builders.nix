# SPDX-License-Identifier: Apache-2.0

/**
  One builder on every node, which stays. nixidae/nixidae#1544.

  A build pod costs seconds before its build starts, and half of all builds are shorter than that. This DaemonSet's
  pod is the builder pod of `nixkube.pynixd.builder`, with three differences:

  - It dials central's reverse acceptor and stays registered, so a build starts at once, and finds the inputs of the
    builds before it.
  - Its builds share one cgroup, whose limit pynixd moves so that `memoryFloor` of the node's memory stays free. A
    build that takes the rest ends alone, and central gives it to a build pod.
  - What its builds hold is the memory request of a placeholder pod on the node (`pods/resize`), so the scheduler
    puts no pod on memory that builds use. An ordinary pod that needs the room preempts the placeholder, never the
    builder: a builder that asked for the memory itself was preempted with every build it ran (measured).

  The container has no privilege. nixkube's NRI plugin gives it its own cgroup writable, and it builds under the
  seccomp profile of the build pods.
*/
{
  config,
  lib,
  csiPkgs,
  curPkgs,
  ekn,
  nixkubeLib,
  ...
}:
let
  inherit (ekn.lib) packageRef;
  inherit (nixkubeLib) podConfig;
  cfg = config.nixkube;
  own = cfg.nodeBuilders;
  name = "nixkube-node-builder";
  container = "pynixd";
  labels = cfg.labels // {
    "app.kubernetes.io/component" = "node-builder";
  };
  matchLabels = cfg.matchLabels // {
    "app.kubernetes.io/component" = "node-builder";
  };
  room = {
    name = "nixkube-node-builder-room";
    labels = cfg.labels // {
      "app.kubernetes.io/component" = "node-builder-room";
    };
    matchLabels = cfg.matchLabels // {
      "app.kubernetes.io/component" = "node-builder-room";
    };
  };
  key = "/etc/ssh-key/id_ed25519";

  settings = lib.recursiveUpdate cfg.pynixd.builder.settings (
    lib.recursiveUpdate {
      reverse_initiator = {
        enabled = true;
        acceptor_host = "pynixd";
        acceptor_port = 2235;
        max_jobs = own.maxJobs;
        # The pod's own hold one more for each cordoned node, from the DaemonSet controller.
        node_tolerations = cfg.node.tolerations;
        # central pins the cluster key, and this builder serves central alone.
        server_host_key_paths = [ key ];
        controller_keys = [ "${key}.pub" ];
      };
      # The pod stays for days, and without these its store only grows. Below what makes the kubelet act on the same
      # disk: it removes images at 85 % and evicts pods at 90 %, and does not count this volume as the builder's.
      gc_high_watermark = 0.8;
      stores.local = {
        type = "local-socket";
        monitor = true;
        # pynixd takes the two below only for a store that it serves itself, as it does here.
        managed = true;
        # An age turns the rule on. Under the target nothing goes: the next build may need it.
        gc_allow_execute = true;
        gc_max_age = 24 * 3600;
        gc_target_usage = 0.7;
        pressure = {
          memory_floor_mb = own.memoryFloor;
          shared_cgroup = "/run/nixkube/kubepods";
          # nixkube's NRI plugin mounts it, on a kernel that has the file.
          reclaim_file = "/run/nixkube/kubepods/memory.reclaim";
          swap_hold = {
            swappiness = "/run/nixkube/node/swappiness";
            lru_gen = "/run/nixkube/node/lru_gen";
            saved = "/run/nixkube/node/swap-saved";
          };
          yield_cpu = true;
          # On a file system that others use, the limit makes them wait longer.
          yield_disk_ms = if own.volume.size == null then null else 2;
          pod_request = {
            selector = "app.kubernetes.io/component=node-builder-room";
            builders = "app.kubernetes.io/component=node-builder";
            container = "room";
          };
        };
      };
    } own.settings
  );

  template = config.kubernetes.resources.${cfg.namespace}.PodTemplate.nixkube-builder.template;
  spec = removeAttrs template.spec [
    "affinity"
    "restartPolicy"
  ];
  # The rendered template holds plain lists, so a named list over one would replace it.
  overName = name: change: map (entry: if entry.name == name then change entry else entry);
  field = name: fieldPath: {
    inherit name;
    valueFrom.fieldRef = { inherit fieldPath; };
  };
  store = lib.findFirst (volume: volume.name == "nix-store") (throw "no nix-store") spec.volumes;
  # The CSI volume brings what the builder runs. The store starts as a copy of it.
  ownVolume =
    volumes:
    overName "nix-store" (_: {
      name = "nix-store";
      ephemeral.volumeClaimTemplate = {
        metadata.labels = labels;
        spec = {
          accessModes = [ "ReadWriteOnce" ];
          resources.requests.storage = own.volume.size;
        }
        # Not a null: see `volumeClaimTemplates` in ./pynixd.nix.
        // lib.optionalAttrs (own.volume.storageClassName != null) {
          inherit (own.volume) storageClassName;
        };
      };
    }) volumes
    ++ [ (store // { name = "nix-seed"; }) ];
  builder = lib.findFirst (entry: entry.name == container) (throw "no ${container}") spec.containers;
  fillStore = {
    name = "fill-store";
    inherit (builder) image;
    command = [
      "/nix/var/result/bin/pynixd-nixkube-fill-store"
      "/nix"
      "/volume/nix"
    ];
    volumeMounts = [
      {
        name = "nix-seed";
        mountPath = "/nix";
        subPath = "nix";
      }
      {
        name = "nix-store";
        mountPath = "/volume";
      }
    ];
  };
in
{
  options.nixkube.nodeBuilders = {
    enable = lib.mkEnableOption "one long-lived builder on every node, beside the build pods";
    memoryFloor = lib.mkOption {
      type = lib.types.ints.positive;
      default = 2048;
      description = ''
        MiB of the node's memory that builds leave free. The kubelet evicts pods at 100 MiB by default and looks
        every 10 s, so a floor near that is too low.
      '';
    };
    baseMemory = lib.mkOption {
      type = lib.types.ints.positive;
      default = 256;
      description = "MiB the builder pod asks for: what pynixd needs. The placeholder pod asks for what the builds hold.";
    };
    priorityClassName = lib.mkOption {
      type = lib.types.str;
      default = "nixkube-node-builder";
      description = "The builder's PriorityClass, below every ordinary pod and above the build pods.";
    };
    maxJobs = lib.mkOption {
      type = lib.types.ints.positive;
      default = 16;
      description = "Builds that one node runs at once. pynixd lowers it while the node is under pressure.";
    };
    drainSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 3600;
      description = "The pod's grace period: how long its running builds have to end when the DaemonSet replaces it.";
    };
    nodeDrainSeconds = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 600;
      description = ''
        How long running builds hold up a node that goes: a builder that is evicted while its node is cordoned, or has
        a taint that `nixkube.node.tolerations` does not tolerate. After this time the builds start again on another
        node, with no failure counted. A `NixOSRollout` waits as long before it restarts the node. With 0, nothing
        waits. An update of the DaemonSet has `drainSeconds`.
      '';
    };
    volume = {
      size = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Size of a volume of its own for each builder's store, a generic ephemeral volume. `null`: the store is in a
          CSI volume on the node's disk, with no limit but the disk's.

          With it, a build that writes too much finds its own volume full, and not the node's disk. Builds also give way
          when other volumes on the same disk wait. A node needs room for two: an update starts the new pod beside the
          old one. The store of a new pod holds what the builder runs, and no input of a build.
        '';
        example = "60Gi";
      };
      storageClassName = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = "StorageClass of that volume, one with storage on each node. `null`: the cluster's default.";
        example = "topolvm";
      };
    };
    settings = lib.mkOption {
      inherit (curPkgs.formats.json { }) type;
      default = { };
      description = "pynixd settings of these builders, over those of `nixkube.pynixd.builder.settings`.";
      example.log_level = "DEBUG";
    };
  };

  config = lib.mkIf (cfg.enable && own.enable) {
    assertions =
      podConfig.assertions "nixkube.nodeBuilders.settings" settings
        config.kubernetes.resources.${cfg.namespace}.DaemonSet.${name}.spec.template.metadata.annotations
      ++ [
        {
          assertion = cfg.pynixd.enable && cfg.buildPods.enable && cfg.buildPods.builds;
          message = "nixkube.nodeBuilders needs nixkube.pynixd.enable and nixkube.buildPods.builds: the builders register at the build pods' acceptor, and a build that does not fit a node's builder goes to a pod.";
        }
      ];
    nixkube.pynixd.controller.settings = {
      reverse_acceptor = {
        authorized_builder_keys = [ "${key}.pub" ];
        node_drain_seconds = own.nodeDrainSeconds;
      };
      provisioning.kubernetes.node_builds_annotation = "nixkube.nixidae.org/builds";
      # The DaemonSet takes the place of the builder Jobs. Below an operator's own value.
      builder-min = lib.mkOverride 900 0;
      builder-max = lib.mkOverride 900 0;
    };
    # Above the build pods (-2, -1 in ./build-pods.nix): one build goes before many do. Below every ordinary pod.
    # Not `system-node-critical`: the kubelet never evicts such a pod, and takes an innocent one for its builds.
    kubernetes.resources.none.PriorityClass = {
      ${own.priorityClassName} = {
        metadata.labels = labels;
        value = -1;
        preemptionPolicy = "Never";
        globalDefault = false;
        description = "nixkube's builder on each node.";
      };
      ${room.name} = {
        metadata.labels = room.labels;
        value = -3;
        preemptionPolicy = "Never";
        globalDefault = false;
        description = "The memory that nixkube's builds hold: any pod that needs the room takes it.";
      };
    };
    kubernetes.resources.${cfg.namespace} = {
      # Its own account: the pod runs builds, and nixkube's account reads the namespace's Secrets.
      ServiceAccount.${name}.metadata.labels = labels;
      Role.${name} = {
        metadata.labels = labels;
        rules = [
          {
            apiGroups = [ "" ];
            resources = [ "pods" ];
            verbs = [ "list" ];
          }
          {
            apiGroups = [ "" ];
            resources = [ "pods/resize" ];
            verbs = [ "patch" ];
          }
        ];
      };
      RoleBinding.${name} = {
        metadata.labels = labels;
        subjects = lib.mkNamedList { ${name}.kind = "ServiceAccount"; };
        roleRef = {
          kind = "Role";
          inherit name;
          apiGroup = "rbac.authorization.k8s.io";
        };
      };
      DaemonSet.${room.name} = {
        metadata.labels = room.labels;
        metadata.annotations."nixkube/discard" = "true";
        spec = {
          selector.matchLabels = room.matchLabels;
          template = {
            metadata.labels = room.labels;
            spec = {
              priorityClassName = room.name;
              automountServiceAccountToken = false;
              terminationGracePeriodSeconds = 0;
              inherit (spec) nodeSelector;
              inherit (cfg.node) tolerations;
              volumes = [
                {
                  name = "nix";
                  csi = {
                    driver = "nixkube";
                    volumeAttributes = lib.mapAttrs (
                      system: pkgs: "${packageRef "nixkube-room-${system}" pkgs.pkgsStatic.busybox}"
                    ) csiPkgs;
                  };
                }
              ];
              containers = lib.mkNamedList {
                room = {
                  image = cfg.images.scratch;
                  imagePullPolicy = cfg.pullPolicies.scratch;
                  # A volume for each system, as the builder's: its path is there before the pod runs.
                  command = [
                    "/nix/var/result/bin/sleep"
                    "infinity"
                  ];
                  volumeMounts = [
                    {
                      name = "nix";
                      mountPath = "/nix";
                      subPath = "nix";
                    }
                  ];
                  resources.requests = {
                    cpu = "1m";
                    memory = "1Mi";
                  };
                };
              };
            };
          };
        };
      };
      DaemonSet.${name} = {
        metadata.labels = labels;
        metadata.annotations."nixkube/discard" = "true";
        spec = {
          selector.matchLabels = matchLabels;
          # The next pod starts beside the one that still builds.
          updateStrategy = {
            type = "RollingUpdate";
            rollingUpdate = {
              maxSurge = 1;
              maxUnavailable = 0;
            };
          };
          template = {
            metadata = {
              inherit labels;
              annotations =
                template.metadata.annotations
                // {
                  "nixkube.nixidae.org/delegate-cgroup" = container;
                }
                // podConfig.annotations settings;
            };
            spec =
              lib.recursiveUpdate spec {
                serviceAccountName = name;
                # The template's builders call no API. This one writes the memory request of the placeholder.
                automountServiceAccountToken = true;
                inherit (own) priorityClassName;
                inherit (cfg.node) tolerations;
                terminationGracePeriodSeconds = own.drainSeconds;
                containers = overName container (
                  own':
                  lib.recursiveUpdate own' {
                    env = own'.env ++ [
                      (field "KUBE_POD_NAME" "metadata.name")
                      (field "KUBE_NODE_NAME" "spec.nodeName")
                    ];
                    resources.requests.memory = "${toString own.baseMemory}Mi";
                  }
                ) spec.containers;
                volumes = overName "builder-config" (volume: { inherit (volume) name; } // podConfig.volume) (
                  if own.volume.size == null then spec.volumes else ownVolume spec.volumes
                );
              }
              // lib.optionalAttrs (own.volume.size != null) {
                initContainers = [ fillStore ];
              };
          };
        };
      };
    };
  };
}
