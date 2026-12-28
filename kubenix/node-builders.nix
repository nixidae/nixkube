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

  With `hostStore.enable` it is privileged, and builds into the store of a NixOS host (nixidae/nixidae#2310). The only path
  of the host that it mounts is `/nix`. The CSI volume then holds what the pod runs, at `env`.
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
  onHost = own.hostStore.enable;
  # Not at `/nix`, which is the host's. `var/result` there names a path of the host's store.
  env = "/nixkube";
  buildVolume = "/build";
  # `pynixd machine-memory`, which keeps the node's other work out of swap. The builder may only ask it.
  nodeMemory = "node-memory";
  nodeMemoryDir = "/run/nixkube/node-memory";
  nodeMemorySocket = "${nodeMemoryDir}/sock";
  nodeMemoryVolumes = [
    {
      name = nodeMemory;
      emptyDir.sizeLimit = "1Mi";
    }
    # Its program is not in the builder's store, which the builder writes.
    (lib.recursiveUpdate store {
      name = "node-memory-env";
      csi.readOnly = true;
    })
  ];
  configDir = "/etc/builder-config";

  nixSettings = cfg.pynixd.builder.nixConfig.settings;
  storeSettings =
    if onHost then
      {
        # The host's store has a collector: the host's own, or the node pod's (`nixkube.hostStore.gc.enable`).
        gc_enabled = false;
        stores.local = {
          pressure.builds_parent = own.hostStore.buildCgroup;
          # The pod sees /nix alone, and most roots of the host point to its /run and its home directories.
          gc_elsewhere = true;
          # The node pod's pynixd raises the version of the database. An update restarts that pod too, and its older
          # pynixd does not start on a newer version: the node would then mount nothing. With nix-daemon there, no
          # other pynixd is on the store.
          migrate = cfg.node.storeServer == "nix-daemon";
          # A build must not see the processes of the container, which holds the cluster's key.
          require_own_proc = true;
          # The node pod's pynixd links what is in the store.
          deferred_optimise = false;
          nix_config = {
            build_dir = "${buildVolume}/nix";
            sandbox = "true";
            auto_optimise_store = true;
            # Placement reads it. It starts no collection, with `gc_elsewhere`.
            min_free = own.hostStore.minFree * 1024 * 1024;
            # A build gets 65536 ids of its own. The locks are in the host's /nix/var/nix, so its Nix takes others.
            auto_allocate_uids = true;
            # The nix.conf of the builder Jobs, which this pod has too, names a range that is not the host's.
            start_id = nixSettings.start-id or 872415232;
            experimental_features = lib.unique (
              nixSettings.experimental-features or [ ]
              ++ [
                "auto-allocate-uids"
                "cgroups"
              ]
            );
            # pynixd proves `kvm` and `uid-range` with a build, and offers what it proved.
            system_features = lib.unique (
              nixSettings.system-features or [ ] ++ [ "uid-range" ] ++ lib.optional own.hostStore.kvm "kvm"
            );
          };
        };
      }
    else
      {
        # The pod stays for days, and without these its store only grows. Below what makes the kubelet act on the same
        # disk: it removes images at 85 % and evicts pods at 90 %, and does not count this volume as the builder's.
        gc_high_watermark = 0.8;
        stores.local = {
          # An age turns the rule on. Under the target nothing goes: the next build may need it.
          gc_allow_execute = true;
          gc_max_age = 24 * 3600;
          gc_target_usage = 0.7;
        };
      };
  settings = lib.foldl' lib.recursiveUpdate cfg.pynixd.builder.settings [
    {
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
      stores.local = {
        type = "local-socket";
        monitor = true;
        managed = true;
        pressure = {
          memory_floor_mb = own.memoryFloor;
          # nixkube's NRI plugin mounts its files.
          others_cgroup = "/run/nixkube/kubepods";
          machine_memory_socket = nodeMemorySocket;
          swap_hold = { };
          yield_cpu = true;
          # On a file system that others use, the limit makes them wait longer. The volume holds the store, or with
          # `hostStore` the build directories, and the limit is there.
          yield_disk_ms = if own.volume.size == null then null else 2;
          pod_request = {
            selector = "app.kubernetes.io/component=node-builder-room";
            builders = "app.kubernetes.io/component=node-builder";
            container = "room";
          };
        };
      };
    }
    storeSettings
    own.settings
  ];

  template = config.kubernetes.resources.${cfg.namespace}.PodTemplate.nixkube-builder.template;
  spec =
    removeAttrs template.spec [
      "affinity"
      "restartPolicy"
    ]
    # In place of `nixkube/userns`: a privileged container needs no user namespace. `nixkube-host-check` in the node pod
    # sets these labels.
    // lib.optionalAttrs onHost {
      nodeSelector = {
        "nixkube/host" = "nixos";
        # Only where the host's Nix counts the ids of a build from the same `start-id`.
        "nixkube/host-builder" = "true";
      };
    };
  # The rendered template holds plain lists, so a named list over one would replace it.
  overName = name: change: map (entry: if entry.name == name then change entry else entry);
  field = name: fieldPath: {
    inherit name;
    valueFrom.fieldRef = { inherit fieldPath; };
  };
  store = lib.findFirst (volume: volume.name == "nix-store") (throw "no nix-store") spec.volumes;
  claim.ephemeral.volumeClaimTemplate = {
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
  # The CSI volume brings what the builder runs. The store starts as a copy of it.
  ownVolume =
    volumes:
    overName "nix-store" (_: { name = "nix-store"; } // claim) volumes
    ++ [ (store // { name = "nix-seed"; }) ];
  hostVolumes =
    volumes:
    overName "nix-store" (_: {
      name = "nix-store";
      hostPath = {
        path = "/nix";
        type = "Directory";
      };
    }) volumes
    ++ [
      (lib.recursiveUpdate store {
        name = "nix-env";
        csi.readOnly = true;
      })
      (
        {
          name = "build";
        }
        // (if own.volume.size == null then { emptyDir.sizeLimit = own.hostStore.buildSize; } else claim)
      )
    ];
  # Its securityContext takes the place of the template's: an unprivileged container's profile and capabilities.
  privileged =
    entry:
    entry
    // {
      command = map (lib.replaceStrings [ "/nix/var/result/" ] [ "${env}/var/result/" ]) entry.command;
      securityContext.privileged = true;
      # A builder that waits for the node pod's schema step answers `/healthz`. Ready by that, it would take the place
      # of the old builder, which works.
      readinessProbe = lib.recursiveUpdate entry.readinessProbe { httpGet.path = "/readyz"; };
      env =
        overName "HOME"
          (_: {
            name = "HOME";
            # The template's is below /nix, where the node pod has it too.
            value = "/root";
          })
          (
            overName "PYNIXD_CONFIG" (_: {
              name = "PYNIXD_CONFIG";
              value = "${configDir}/config.json";
            }) entry.env
          )
        ++ [
          {
            name = "HOST_STORE";
            value = "true";
          }
          {
            name = "PATH";
            value = "${env}/var/result/bin";
          }
        ];
      volumeMounts =
        overName "builder-config" (mount: mount // { mountPath = configDir; }) (
          overName "nix-store" (_: {
            name = "nix-store";
            mountPath = "/nix";
          }) entry.volumeMounts
        )
        ++ [
          {
            name = "nix-env";
            mountPath = env;
            subPath = "nix";
            readOnly = true;
          }
          {
            name = "build";
            mountPath = buildVolume;
          }
        ];
    };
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
  # A sidecar: it starts before the builder, and stays until the last build of a drained one ends. It takes no CPU limit,
  # as the node needs it most when it is busy.
  nodeMemoryContainer = {
    name = nodeMemory;
    inherit (builder) image;
    restartPolicy = "Always";
    command = [
      "/nix/var/result/bin/pynixd-nixkube-node-memory"
      "--socket"
      nodeMemorySocket
      "--reclaim"
      "/run/nixkube/kubepods/memory.reclaim"
      "--floor-mb"
      (toString own.memoryFloor)
      "--swappiness"
      "/run/nixkube/node/swappiness"
      "--lru-gen"
      "/run/nixkube/node/lru_gen"
      "--swap-saved"
      "/run/nixkube/node/swap-saved"
    ];
    securityContext = {
      allowPrivilegeEscalation = false;
      readOnlyRootFilesystem = true;
      seccompProfile.type = "RuntimeDefault";
      capabilities.drop = [ "ALL" ];
    };
    resources.requests = {
      cpu = "5m";
      memory = "48Mi";
    };
    volumeMounts = [
      {
        name = "node-memory-env";
        mountPath = "/nix";
        subPath = "nix";
        readOnly = true;
      }
      {
        name = nodeMemory;
        mountPath = nodeMemoryDir;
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
    hostStore = {
      enable = lib.mkEnableOption null // {
        description = ''
          Build into the store of the host, so a node holds each path once: what the host has is there for a build, and
          the output of a build is there for the host. Needs `nixkube.hostStore.enable`. The builder then runs only on nodes
          whose host runs NixOS. nixidae/nixidae#2310.

          The builder is privileged, and the sandbox is the only wall around a build, as on a machine with a Nix daemon.
          A build that escapes is root on the node, and on a control-plane node it reaches the whole cluster.
          pynixd refuses each build that would run outside the sandbox. A privileged container has no seccomp profile of
          the runtime; the sandbox puts Nix's own filter on each build.

          The host trusts what central sends and what a build makes, with no signature. It so trusts whoever may
          administer central.
        '';
      };
      kvm = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Offer the system feature `kvm` on each node whose `/dev/kvm` works. Only a build that requires it gets the device.
        '';
      };
      buildSize = lib.mkOption {
        type = lib.types.str;
        default = "60Gi";
        description = ''
          How much the build directories may hold on the node's disk, without `nixkube.nodeBuilders.volume`. Over it the
          kubelet evicts the builder, and its builds start again.
        '';
      };
      buildCgroup = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          A cgroup of the node below which the builds run. The kernel weighs a pod against other pods with one weight, and
          pynixd in the pod brings the store paths that pods wait for, so the pod cannot have the lowest one. Below a cgroup
          of their own with a low weight, builds alone come after everything else.

          Name a systemd service of the node with `Delegate=`, `DelegateSubgroup=` and an idle process, in a slice with a low
          `CPUWeight=` and `IOWeight=`. A node without it runs no builder: the pod does not start and says why. A stop
          of the service ends the builds. `null`: the builds run in the pod. nixidae/nixidae#2324.
        '';
        example = "/sys/fs/cgroup/builds.slice/nixkube.service";
      };
      minFree = lib.mkOption {
        type = lib.types.ints.unsigned;
        default = 8192;
        description = ''
          MiB that stay free on the host's file system: a node with less gets no new build. Keep it above the free space at
          which the kubelet evicts pods, 10 % of the disk by default, and below that at which the host's store is collected.
        '';
      };
      startId = lib.mkOption {
        type = lib.types.int;
        internal = true;
        readOnly = true;
        # The last is Nix's default (`local-settings.hh`), 0x34000000.
        default = settings.stores.local.nix_config.start_id or nixSettings.start-id or 872415232;
        description = "The `start-id` these builders use, which `nixkube-host-check` compares with the host's.";
      };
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

          With `hostStore.enable`, the volume holds the build directories and not the store. `null`: an `emptyDir`.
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
        {
          assertion = !onHost || cfg.hostStore.enable;
          message = "nixkube.nodeBuilders.hostStore.enable needs nixkube.hostStore.enable: the CSI volume with the builder's program must name paths of the host's store.";
        }
        {
          assertion =
            !onHost
            || lib.all (local: local.enforce_sandbox or true) [
              settings.stores.local
              (cfg.pynixd.controller.settings.stores.local or { })
              (cfg.buildPods.podSettings.stores.local or { })
            ];
          message = "nixkube.nodeBuilders.hostStore.enable refuses enforce_sandbox = false, for these builders, for central and for the build pods: a build outside the sandbox is root on the node, or gives the host's store a path with no signature.";
        }
        {
          assertion =
            !onHost
            || (settings.stores.local.require_own_proc or false && settings.stores.local.gc_elsewhere or false);
          message = "nixkube.nodeBuilders.hostStore.enable refuses require_own_proc = false and gc_elsewhere = false: a build could see the processes of the builder, which holds the cluster's key, or the builder could delete paths that the host uses.";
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
                  "nixkube.nixidae.org/node-memory" = nodeMemory;
                }
                // podConfig.annotations settings;
            };
            spec = lib.recursiveUpdate spec {
              serviceAccountName = name;
              # The template's builders call no API. This one writes the memory request of the placeholder.
              automountServiceAccountToken = true;
              inherit (own) priorityClassName;
              inherit (cfg.node) tolerations;
              terminationGracePeriodSeconds = own.drainSeconds;
              containers = overName container (
                template':
                let
                  own' = if onHost then privileged template' else template';
                in
                lib.recursiveUpdate own' {
                  env = own'.env ++ [
                    (field "KUBE_POD_NAME" "metadata.name")
                    (field "KUBE_NODE_NAME" "spec.nodeName")
                  ];
                  resources.requests.memory = "${toString own.baseMemory}Mi";
                  volumeMounts = own'.volumeMounts ++ [
                    {
                      name = nodeMemory;
                      mountPath = nodeMemoryDir;
                      readOnly = true;
                    }
                  ];
                }
              ) spec.containers;
              initContainers = [
                nodeMemoryContainer
              ]
              ++ lib.optional (own.volume.size != null && !onHost) fillStore;
              volumes =
                nodeMemoryVolumes
                ++ overName "builder-config" (volume: { inherit (volume) name; } // podConfig.volume) (
                  if onHost then
                    hostVolumes spec.volumes
                  else if own.volume.size == null then
                    spec.volumes
                  else
                    ownVolume spec.volumes
                );
            };
          };
        };
      };
    };
  };
}
