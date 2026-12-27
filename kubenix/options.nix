# SPDX-License-Identifier: Apache-2.0

{
  config,
  curPkgs,
  lib,
  nixkubeLib,
  # The caller's `_module.args.sources`; ./default.nix falls back to this
  # repository's own lock (#79).
  sources,
  ...
}:
let
  cfg = config.nixkube;
  defaultLoggers = {
    "nixkube".level = "INFO";
    "nixkube.store_server.nix".level = "WARNING";
    "httpx".level = "WARNING";
  };
in
{
  imports = [
    (lib.mkRenamedOptionModule [ "nixkube" "cache" ] [ "nixkube" "pynixd" ])
  ];
  options.nixkube = {
    enable = lib.mkEnableOption "nixkube";
    undeploy = lib.mkOption {
      description = ''
        Remove nixkube from the nodes. Set `nixkube.enable = false` with it.

        Remove the pods that use nixkube first. A privileged DaemonSet, `nixkube-cleanup`, then
        deletes the store at `nixkube.hostMountPath` and the seccomp profile of the build pods on
        each node. The other objects of nixkube go when your apply prunes. Turn this option off
        afterwards, to remove the DaemonSet.
      '';
      type = lib.types.bool;
      default = false;
    };
    deploySecrets = lib.mkOption {
      description = ''
        Run the job that makes the cluster's SSH key and signing key. When you
        turn it off, you make `Secret/ssh-key`, `ConfigMap/ssh-dynauth` and
        `Secret/nix-key` yourself, for example with Sealed Secrets.
      '';
      type = lib.types.bool;
      default = true;
    };
    namespace = lib.mkOption {
      description = "Which namespace to deploy nixkube to";
      type = lib.types.str;
      default = "nixkube";
    };
    knownHosts = lib.mkOption {
      description = ''
        SSH host keys to accept when connecting to cache.
        Keys are written to known_hosts on nodes so they can connect without interactive verification.
      '';
      type = lib.types.attrsOf (lib.types.either lib.types.str lib.types.path);
      apply = lib.mapAttrs (n: v: lib.trim (if lib.typeOf v == "path" then builtins.readFile v else v));
      default = { };
      example = lib.literalExpression ''
        {
          "nix-cache" = "ssh-ed25519 AAAA...";
        }
      '';
    };
    metadata = lib.mkOption {
      description = "Metadata (labels, annotations) applied to nixkube resources";
      inherit ((curPkgs.formats.json { })) type;
      default = { };
    };
    version = lib.mkOption {
      internal = true;
      type = lib.types.str;
      default =
        let
          pyproject = builtins.fromTOML (builtins.readFile ../pkgs/nixkube/pyproject.toml);
        in
        pyproject.project.version;
    };
    imagePullPolicy = lib.mkOption {
      description = ''
        How every container that runs nixkube's own image gets it, unless
        `pullPolicies` relaxes it for that image.

        `Always` for a cluster: the tag moves, and a node holding an older
        image under the same name would run it forever.

        `IfNotPresent` for a test that imported the image this checkout
        built. `Always` sends kubelet to the registry whatever is on the
        node, so the test then runs whatever was published last and cannot
        see a local change at all -- which is how `appstarter`'s image
        fallback shipped broken. Only nixkube's own containers take this;
        the CSI sidecars come from registry.k8s.io and still pull.
      '';
      type = lib.types.enum [
        "Always"
        "IfNotPresent"
        "Never"
      ];
      default = "Always";
    };
    pullPolicies = lib.mkOption {
      internal = true;
      readOnly = true;
      description = ''
        By image in `images`, the `imagePullPolicy` of its containers. A ref
        pinned by digest names one content, so `Always` becomes
        `IfNotPresent` for it. Kubelet pulls one image at a time on a node,
        and each check of an `Always` image waits about 0.5 s for the
        registry in that queue (measured on sg1: a build pod per 0.5 s).
      '';
      type = lib.types.attrsOf lib.types.str;
      default = lib.mapAttrs (
        _: image:
        if cfg.imagePullPolicy == "Always" && lib.hasInfix "@sha256:" image then
          "IfNotPresent"
        else
          cfg.imagePullPolicy
      ) cfg.images;
    };
    images = {
      nix = lib.mkOption {
        description = ''
          The image of every init container: appstarter, and the environments
          it falls back to.

          The default is a content tag, from the store hash of the image this
          checkout builds, so it names one content and rendering builds no
          image. Set any ref instead, such as `ghcr.io/nixidae/nixkube/nix:main`,
          to run an image this checkout did not build; set `imagePullPolicy`
          to `Always` with a tag that moves.
        '';
        type = lib.types.str;
        default =
          (import ../niximage.nix {
            pkgs = curPkgs;
            inherit lib sources;
            inherit (cfg) dinix;
          }).refFor
            (lib.attrNames (lib.filterAttrs (_: enabled: enabled) cfg.systems));
        defaultText = lib.literalMD "the content tag of this checkout's image, for `nixkube.systems`";
        example = "ghcr.io/nixidae/nixkube/nix:main";
      };
      scratch = lib.mkOption {
        description = ''
          The image of the main containers. It holds nothing but
          `PATH=/nix/var/result/bin`; `appstarter run` starts the program out
          of the store. The default pins the digest of `scratchImage.index`.
        '';
        type = lib.types.str;
        default = "ghcr.io/nixidae/nixkube/scratch@${(import ../nix/scratch-digest.nix).digest}";
        defaultText = lib.literalMD "the digest of `scratchImage.index`";
      };
    };
    nix = {
      package = lib.mkOption {
        description = "Nix package to use for nix.conf generation and daemon";
        type = lib.types.package;
        default = curPkgs.nix;
      };
    };
    nixConfig = lib.mkOption {
      description = ''
        Shared nix.conf defaults inherited by node, pynixd controller, and builder.

        Lines of `extraOptions` come after all `settings`, so one there also wins over the `settings` of a role.
      '';
      type = (import ./nixOptions.nix) {
        pkgs = curPkgs;
        nix = config.nixkube.nix.package;
      };
    };
    hostMountPath = lib.mkOption {
      description = "Where on the host to put nixkube store, / is untested and not recommended";
      type = lib.types.path;
      default = "/var/lib/nixkube";
    };

    hostStore.enable = lib.mkOption {
      description = ''
        Share the host's /nix with nixkube on nodes whose host runs NixOS.
        nixidae/nixidae#360.

        The node DaemonSet becomes two. `nix-node-host` mounts the host's
        /nix; `nix-node-separate` keeps nixkube's own store at
        `hostMountPath` everywhere else. They split on the
        `nixkube/host=nixos` Node label, which each pod's first init
        container, `nixkube-host-check`, sets or removes: a pod on the wrong
        host moves its node to the other DaemonSet and never starts.

        The store is shared, the daemon is not. nixkube runs its own
        store server on the host's /nix, at
        /nix/var/nixkube/daemon-socket/socket, with nixkube's substituters,
        keys and SSH configuration; the host's daemon cannot reach those.
        The two coordinate through the store's own locks, as any two Nix
        processes on one store do. The pod shares the host's pid namespace,
        because Nix names temporary roots by pid. nixkube refuses to start
        its server with a Nix that could write the store's database in a form
        that the host's Nix cannot read, such as a newer one.

        In host mode the host owns garbage collection, unless
        `hostStore.gc.enable` gives it to the node's pynixd. nixkube keeps its
        GC roots, under /nix/var/nix/gcroots, correct and never sweeps or
        copies the store. Its state (/nix/var/nixkube) lives in the host's
        /nix/var.
      '';
      type = lib.types.bool;
      default = false;
    };

    hostStore.gc.enable = lib.mkOption {
      description = ''
        Collect the host's store with the pynixd of `nix-node-host`, in place
        of the host's own collector. Needs `node.storeServer =
        "pynixd-daemonless"`. nixidae/nixidae#1684.

        pynixd reads every GC root target outside the store (`/run/current-system`,
        `/home/u/result`) under the pod's bind of the host's / at /host, and
        refuses to collect while /host/run/current-system names no store path.
        The policy is `node.pynixd.settings`: `gc_high_watermark`, and on the
        local store `gc_target_usage`, `gc_max_age`, and `gc_allow_execute`,
        without which pynixd only plans. nixkube itself still never sweeps a
        host store.

        Turn off the host's own collection (`nix.gc.automatic`, `min-free`) in
        the same change: two collectors on one store make neither one's plan
        mean anything.
      '';
      type = lib.types.bool;
      default = false;
    };

    csi.composefs = lib.mkOption {
      description = ''
        Present a CSI volume as one composefs mount where the node's kernel
        can: an EROFS image of the closure over the store. The node probes its
        kernel once and keeps the hardlink tree where the probe fails (Linux
        before 6.5, no EROFS -- Talos and GKE's COS among them).
        nixidae/nixidae#520.

        False keeps the hardlink tree on every node. A node that shares its
        host's store (`hostStore.enable`) has no hardlink tree, so there it
        refuses the publish instead.
      '';
      type = lib.types.bool;
      default = true;
    };

    nixosHost.enable = lib.mkOption {
      description = ''
        Render the `nixkube-nixos-host` PodTemplate, the NixOSRollout CRD and
        its controller. A Job made from the template switches a NixOS host to
        a system, arms a revert, disarms it or runs it. The controller makes
        those Jobs for each NixOSRollout (nixidae/nixidae#359).

        A change to the kernel, the initrd or the kernel modules takes a
        reboot. The controller cordons and drains the node through the
        eviction API, makes the system the boot default, reboots the host
        and uncordons it once it is Ready again. No revert is armed on that
        path. A host that imports nixkube's `nixosModules.host` with
        `nixkube.host.bootAssessment.enable` falls back to its old system
        when the new one boots no Ready Node; the rollout then halts with
        the node cordoned.

        Whoever can create a Job from it chooses what a machine runs, as
        root.
      '';
      type = lib.types.bool;
      default = false;
    };

    nixosHost.revertDelay = lib.mkOption {
      description = ''
        Seconds after a switch starts before the host reverts on its own,
        unless a `disarm` Job ran first. It must outlast the switch and its
        confirmation: it is the recovery when no pod can run on the node.
      '';
      type = lib.types.ints.positive;
      default = 1200;
    };

    nixosHost.resyncSeconds = lib.mkOption {
      description = ''
        Seconds between two passes of the NixOSRollout controller. Each pass
        lists every NixOSRollout and every Node.
      '';
      type = lib.types.ints.positive;
      default = 5;
    };

    nixosHost.storeWaitSeconds = lib.mkOption {
      description = ''
        Seconds the NixOSRollout controller waits for pynixd to answer
        before a build that pynixd's absence failed becomes BuildFailed.
        pynixd restarts on a nixidae bump, often in the same apply that
        changes a rollout's source.

        A switch or boot Job waits as long before it copies the system from
        pynixd: a node that has just booted may not resolve names yet.
      '';
      type = lib.types.ints.positive;
      default = 600;
    };

    nixosHost.jobTTLSeconds = lib.mkOption {
      description = ''
        Seconds a finished switch, disarm or revert Job stays, with its pod
        and log, before Kubernetes deletes it.
      '';
      type = lib.types.ints.positive;
      default = 86400;
    };

    nri.composefs = lib.mkOption {
      description = ''
        Give an NRI container its /nix as one composefs mount where the node's
        kernel can: the same image and probe as `csi.composefs`. Where the
        probe fails, the container gets the bind farm. VM runtimes always get
        a hardlink tree.

        False keeps the bind farm on every node.
      '';
      type = lib.types.bool;
      default = true;
    };

    nri.sweepInterval = lib.mkOption {
      description = ''
        Seconds between two sweeps of NRI volumes whose container the
        runtime no longer lists. The plugin also sweeps on each container
        removal and each reconnect; this catches a removal the runtime sends
        no event for, such as one after a containerd restart.
      '';
      type = lib.types.numbers.positive;
      default = 30;
    };

    nri.vmRuntimeHandlers = lib.mkOption {
      description = ''
        RuntimeClass handlers that run each pod in a virtual machine, such as
        Kata Containers. For these, the NRI plugin shares the container's
        /nix as a bind mount, which the runtime passes into the VM over
        virtio-fs, and the container waits for it before its own command.

        Read-only only. A writable /nix and store path mounts are refused.
      '';
      type = lib.types.listOf lib.types.str;
      default = [ "kata" ];
    };

    nri.excludeRuntimeHandlers = lib.mkOption {
      description = ''
        RuntimeClass handlers, as shell globs, whose pods the NRI plugin
        leaves alone: confidential runtimes such as Contrast and Kata's
        SEV-SNP, TDX and CoCo handlers. Their pods bring their own store in
        the image, and a mount or argument the node adds fails the pod's
        attestation policy.
      '';
      type = lib.types.listOf lib.types.str;
      default = [
        "contrast-*"
        "kata-*snp*"
        "kata-*tdx*"
        "kata-*coco*"
      ];
    };

    nri.storeRequests = {
      namespaces = lib.mkOption {
        description = ''
          Namespaces whose pods may ask for store paths while they run, as
          shell patterns: `nested-*` takes namespaces made later. The
          container that `nixkube.nixidae.org/store-requests` names gets a
          socket at `/run/nixkube-store/sock`. The pod must also have the
          annotation `nixkube.nixidae.org/store-volume`. The plugin
          downloads what the container asks for, builds nothing, and mounts
          it read-only in the container's `/nix/store`.
          nixidae/nixidae#1970.

          Empty: no pod may ask.
        '';
        type = lib.types.listOf lib.types.str;
        default = [ ];
      };
      maxPaths = lib.mkOption {
        description = "Store paths one asking container may hold mounted, its pod's closure included.";
        type = lib.types.ints.positive;
        default = 20000;
      };
      maxBytes = lib.mkOption {
        description = "NAR bytes one asking container may add to its store, counted since the plugin started.";
        type = lib.types.ints.positive;
        default = 64 * 1024 * 1024 * 1024;
      };
    };

    nri.registry = {
      enable = lib.mkOption {
        description = ''
          Serve an empty image on each node's loopback, so a container names
          its NixKubeBundle through `image`:
          `localhost:<port>/nkb/<namespace>/<name>`. The NRI plugin
          then does for it what it does for the
          `nixkube.nixidae.org/paths` annotation. HTTPS only, on
          `127.0.0.1` and `[::1]` of the host. The plugin writes its CA to
          `/etc/containers/certs.d/` where the host has `/etc/containers`,
          for CRI-O; containerd needs nothing.
        '';
        type = lib.types.bool;
        default = true;
      };
      port = lib.mkOption {
        description = ''
          The registry's port on the host's loopbacks. The NixKubeBundle
          controller reads it too: an image on it names a resource.
        '';
        type = lib.types.port;
        default = 13337;
      };
      imageAnnotations = lib.mkOption {
        description = ''
          Container annotations where the runtime puts the image as the pod
          wrote it, tried in order. Where none is set, the plugin reads the
          pod from the API server.
        '';
        type = lib.types.listOf lib.types.str;
        default = [
          "io.kubernetes.cri.image-name"
          "io.kubernetes.cri-o.ImageName"
        ];
      };
    };

    verifyStorePaths = lib.mkOption {
      description = ''
        Verify Nix store paths (`nix store verify --recursive`) before mounting
        them into a pod. Off by default: it runs on the container-create path,
        and a large closure took about 130 s there, past the kubelet's deadline
        (nixidae/nixidae#515).
      '';
      type = lib.types.bool;
      default = false;
    };
    tracing = {
      endpoint = lib.mkOption {
        description = ''
          The OTLP/HTTP traces URL each node pod sends spans to, such as
          VictoriaTraces' `http://host:10428/insert/opentelemetry/v1/traces`.
          Each volume publish is a span, under the trace of the pynixd build
          that asked for the pod when its volume names one. `null` sends
          nothing.
        '';
        type = lib.types.nullOr lib.types.str;
        default = null;
      };
      serviceName = lib.mkOption {
        description = "The spans' `service.name`.";
        type = lib.types.str;
        default = "nixkube";
      };
    };

    metrics = {
      enable = lib.mkOption {
        description = ''
          Serve Prometheus metrics from each node pod, on `port`.

          A DaemonSet answers for its own node, so the series are per-node:
          the size and free space of that node's /nix, and what its garbage
          collection and its volumes have done.
        '';
        type = lib.types.bool;
        default = true;
      };
      port = lib.mkOption {
        description = ''
          The port `/metrics` answers on. Arbitrary: nixkube holds no entry
          in the Prometheus port registry.
        '';
        type = lib.types.port;
        default = 9099;
      };
      annotations = lib.mkOption {
        description = ''
          Add `prometheus.io/*` annotations to the node pods, which is what a
          Prometheus configured for annotation discovery reads. Turn this off
          where a PodMonitor or a ServiceMonitor selects the pods instead, so
          that the two do not both scrape.

          Defaults to the opposite of `podMonitor`: an operator ignores these
          annotations, so leaving both on gives a cluster where one discovery
          path is dead and looks live.
        '';
        type = lib.types.bool;
        default = !config.nixkube.metrics.podMonitor;
        defaultText = lib.literalExpression "!config.nixkube.metrics.podMonitor";
      };
      podMonitor = lib.mkOption {
        description = ''
          Emit a `monitoring.coreos.com/v1` PodMonitor selecting the node
          pods.

          **Off by default, because it asserts something about the cluster.**
          A PodMonitor needs the prometheus-operator CRDs to exist, and
          nixkube neither ships them nor assumes them: a consumer installs
          them as its own component and turns this on to say so.

          A PodMonitor and not a `VMPodScrape`, even on a VictoriaMetrics
          cluster. The VictoriaMetrics operator converts prometheus-operator
          objects into its own, and the prometheus-operator kind has a real
          schema, so validation checks this object against an apiserver. A
          VM-native CR declares `x-kubernetes-preserve-unknown-fields` and
          would ship unchecked, which gives up the only reason to prefer one
          kind over the other.

          **The VictoriaMetrics operator converts only what it knew at
          start-up.** On a cluster where the CRDs and this object arrive in
          one apply, the PodMonitor lands, nothing converts it, and nothing
          reports that. Restart the operator once. A PodMonitor that is never
          converted looks exactly like one that is never scraped.
        '';
        type = lib.types.bool;
        default = false;
      };
    };
    nodeBuildTimeout = lib.mkOption {
      description = ''
        Timeout in seconds for Nix build operations on node pods.
        Builds exceeding this timeout will be terminated.
      '';
      type = lib.types.ints.positive;
      default = 300; # 5 minutes
    };
    nodeBuilds = {
      total = lib.mkOption {
        description = ''
          How many `flakeRef` and `nixExpr` builds a node runs at the same
          time. Each is a Nix evaluator in the node pod. The next build waits
          for a turn, and fails when it has none after one minute.
        '';
        type = lib.types.ints.positive;
        default = 8;
      };
      perNamespace = lib.mkOption {
        description = ''
          How many of them the pods of one namespace run. A lower number
          leaves more turns to the other namespaces.
        '';
        type = lib.types.ints.positive;
        default = (cfg.nodeBuilds.total + 1) / 2;
        defaultText = lib.literalExpression "half of nodeBuilds.total";
      };
    };
    loggingConfig = lib.mkOption {
      description = ''
        What the pods of the node DaemonSet and the controllers of `NixOSRollout` and `NixKubeBundle`
        log. pynixd does not read it: set `log_level` in its own settings.
      '';
      default = { };
      type = lib.types.submodule {
        options = {
          renderer = lib.mkOption {
            type = lib.types.enum [
              "json"
              "logfmt"
              "console"
            ];
            default = "json";
            description = ''
              Log output renderer:

              - `"json"` (default): Structured JSON, one object per line. Recommended
                for production and log aggregation (Loki, ELK, Datadog). Each
                structured field is a top-level JSON key, enabling rich queries:
                ```
                {app="nixkube"} | json | elapsed_time > 10
                {app="nixkube"} | json | returncode != 0
                {app="nixkube"} | json | container_id =~ "abc"
                ```

              - `"logfmt"`: `key=value` pairs on a single line. Human-readable and
                machine-parseable. Works well with `stern`, `kubectl logs | grep`,
                and log shippers with native logfmt support (Vector, Fluentd).
                Example line:
                ```
                level=info logger=nixkube.nri event=build_task_completed container_id=abc123
                ```

              - `"console"`: Coloured, aligned output for local development.
                Not suitable for log aggregation or machine parsing.
            '';
            example = "logfmt";
          };
          loggers = lib.mkOption {
            type = lib.types.attrsOf (
              lib.types.submodule {
                options.level = lib.mkOption {
                  type = lib.types.enum [
                    "DEBUG"
                    "INFO"
                    "WARNING"
                    "ERROR"
                    "CRITICAL"
                  ];
                  description = "Log level for this logger.";
                };
              }
            );
            default = defaultLoggers;
            description = ''
              Per-logger level overrides. Keys are Python logger names (dotted hierarchy).
              All loggers under `nixkube.*` inherit from `nixkube` unless individually overridden.
              nixkube's documentation lists them on the page "Logs".
            '';
            example = lib.literalExpression ''
              {
                "nixkube".level = "DEBUG";
                "nixkube.nri".level = "DEBUG";
                "httpx".level = "ERROR";
              }
            '';
          };
          root = lib.mkOption {
            description = "Root logger configuration (catch-all for third-party libraries).";
            default = { };
            type = lib.types.submodule {
              options.level = lib.mkOption {
                type = lib.types.enum [
                  "DEBUG"
                  "INFO"
                  "WARNING"
                  "ERROR"
                  "CRITICAL"
                ];
                default = "WARNING";
                description = "Root logger level. All loggers inherit this unless overridden in `loggers`.";
              };
            };
          };
        };
      };
      example = lib.literalExpression ''
        # JSON renderer (default) — production/Loki
        {
          renderer = "json";
          loggers.nixkube.level = "DEBUG";
          root.level = "WARNING";
        }

        # Logfmt renderer — stern / grep-friendly
        {
          renderer = "logfmt";
          loggers.nixkube.level = "INFO";
        }

        # Console renderer — local development
        {
          renderer = "console";
          loggers.nixkube.level = "DEBUG";
          root.level = "DEBUG";
        }
      '';
    };
    systems = lib.mkOption {
      description = ''
        The CPU architectures of the cluster's nodes: the manifest names
        nixkube's environments for each. Disable aarch64-linux when no node
        has that architecture.
      '';
      type = lib.types.attrsOf lib.types.bool;
      default = {
        "x86_64-linux" = true;
        "aarch64-linux" = true;
      };
      example = lib.literalExpression ''
        {
          "x86_64-linux" = true;
          "aarch64-linux" = false;
        }
      '';
    };
    hostSystem = lib.mkOption {
      description = ''
        Which architecture builds the host-side artefacts: the `nix.conf` and
        JSON config derivations, and the `nix` package that writes them. They
        are built wherever the manifest is rendered, never on a node, so this
        is unrelated to `systems` -- that names what the *nodes* run.

        It falls back to the one enabled system when `systems` names exactly
        one. With two it has no answer to infer, and the evaluation stops with
        "2 architectures are enabled" until you set it. `builtins.currentSystem`
        is not that answer: it is absent under `--pure-eval`, so a module
        that reads it fails every pure consumer on "attribute
        'currentSystem' missing" before they reach anything of their own.
      '';
      type = lib.types.str;
      default =
        let
          enabled = lib.attrNames (lib.filterAttrs (_: e: e) cfg.systems);
        in
        if lib.length enabled == 1 then
          lib.head enabled
        else
          throw ''
            nixkube.hostSystem: ${toString (lib.length enabled)} architectures are enabled, so
            there is no host architecture to infer. Name the one that renders
            the manifest:

              nixkube.hostSystem = "x86_64-linux";

            It is not a node architecture -- `nixkube.systems` stays as it is.
          '';
      defaultText = lib.literalExpression "the one enabled system of nixkube.systems";
      example = "x86_64-linux";
    };

    pkgs = lib.mkOption {
      type = lib.types.path;
      default = sources.nixpkgs;
      internal = true;
    };
    discardStringContext = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Strip Nix string context from every resource annotated
        `nixkube/discard`, so rendering a manifest does not make the deployer
        realise the store paths it names.

        On by default, and it is an optimisation rather than a correctness
        choice. The node and pynixd environments are `buildEnv` outputs, one
        per enabled system, and `buildEnv` sets `allowSubstitutes = false`.
        Keeping their context therefore makes a deployer *build* each of
        them, never fetch them. Measured on an x86_64 machine with binfmt
        off:

          error: Cannot build '...-nodeEnv.drv'
                 Reason: platform mismatch
                 Required system: 'aarch64-linux'

        Its aarch64 dependencies substituted normally; only the `buildEnv`
        output refused. So a deployer who has not arranged foreign-platform
        builds cannot render a manifest for a cluster with a second
        architecture. That is what this avoids, and it is why the default
        holds even though the paths are on cachix: the cache cannot serve a
        derivation that declines to be substituted.

        What it costs. A render does not put these paths on the deploying
        machine. `ekn.cacheTo` pushes each path that the manifest's text
        names, and `ekn` refuses the push when it cannot get one of them.

        Turning this off is reasonable when every enabled system is one the
        deployer can realise, or when `always-allow-substitutes = true` is
        set, which lets the fetch happen despite `allowSubstitutes = false`
        and needs no derivation change. nixkube's own CI instances turn it
        off for exactly that reason.

        nixidae/nixidae#366.
      '';
    };
    checkPynixdSettings = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Ask pynixd, when you build the manifest, whether it takes the settings that each pod gets.
        pynixd refuses a setting that it does not know, and the pod then does not start. With this
        option, the build of the manifest fails first, and names the workload and the setting.

        The check runs pynixd on the machine that builds the manifest, for `nixkube.hostSystem`. The
        text of the manifest is the same with and without it. A command that evaluates the manifest
        and builds nothing does not check, such as `ekn kubeapply --no-cache-push`.
      '';
    };
    settingsChecksOf = lib.mkOption {
      type = lib.types.raw;
      internal = true;
      readOnly = true;
      description = "The checks of `checkPynixdSettings` for one rendered object, as a list of derivations.";
    };
    dinix = lib.mkOption {
      type = lib.types.path;
      internal = true;
      default = sources.dinix;
    };
    labels = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      internal = true;
      description = "All nixkube labels including version (for metadata.labels)";
    };
    matchLabels = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      internal = true;
      description = "nixkube base labels without version (for selector.matchLabels)";
    };
  };
  config =
    let
      mkPkgs =
        system:
        import cfg.pkgs {
          inherit system;
          overlays = [
            (final: prev: { nixkubeSources = sources; })
            (import ../pkgs)
            (
              final: prev:
              let
                callPackage =
                  packagePath:
                  final.callPackage packagePath {
                    inherit (cfg) dinix;
                  };
              in
              {
                nixkube-node-env = final.callPackage ../environments/node {
                  withPynixd = cfg.node.storeServer != "nix-daemon";
                };
                nixkube-pynixd-env = callPackage ../environments/cache;

              }
            )
          ];
        };
      csiPkgs = lib.pipe cfg.systems [
        (lib.filterAttrs (_: enabled: enabled))
        (lib.mapAttrs (system: _: mkPkgs system))
      ];
      settingsCheck = import ../nix/settings-check.nix {
        inherit lib;
        inherit (nixkubeLib) podConfig;
        inherit (cfg) namespace;
        pkgs = curPkgs;
        controllerSettings = if cfg.pynixd.enable then cfg.pynixd.controller.settings else null;
      };
    in
    lib.mkIf cfg.enable {
      # Provide helpers to all modules via _module.args
      _module.args = {
        inherit csiPkgs;
        curPkgs = csiPkgs.${cfg.hostSystem} or (mkPkgs cfg.hostSystem);
        subPath = spath: lib.removePrefix "/" (toString spath);
      };

      # Set default loggers
      nixkube.loggingConfig.loggers = lib.mapAttrsRecursive (_: v: lib.mkDefault v) defaultLoggers;

      nixkube.settingsChecksOf = settingsCheck.checksOf;

      # Set internal label options using the derived values
      nixkube.matchLabels = {
        "app.kubernetes.io/name" = "nixkube";
        "app.kubernetes.io/part-of" = "nixkube";
        "app.kubernetes.io/managed-by" = "nix";
      };
      nixkube.labels = cfg.matchLabels // {
        "app.kubernetes.io/version" = cfg.version;
      };

      kubernetes.transformers = lib.mkMerge [
        (lib.optional cfg.discardStringContext (
          resource:
          let
            mapRecursive =
              f: value:
              if builtins.isAttrs value then
                builtins.mapAttrs (n: v: mapRecursive f v) value
              else if builtins.isList value then
                map (mapRecursive f) value
              else
                f value;
          in
          if resource.metadata.annotations."nixkube/discard" or null == "true" then
            mapRecursive (x: if lib.isString x then builtins.unsafeDiscardStringContext x else x) resource
          else
            resource
        ))
        # Last: the discard takes away the context that this one adds, and another transformer can change settings.
        (lib.mkAfter (lib.optional cfg.checkPynixdSettings settingsCheck.attach))
      ];
    };
}
