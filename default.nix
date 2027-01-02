# SPDX-License-Identifier: Apache-2.0

{
  # Where every dependency lives, as directories. nix/sources.nix says how
  # this repository finds the umbrella that owns them.
  sources ? import ./nix/sources.nix,
  system ? builtins.currentSystem,
  # The caller's package set. nixkube adds its own overlays to it.
  pkgs ? import sources.nixpkgs {
    inherit system;
    config.allowUnfree = true;
    overlays = [ (import ./nix/shared/nix-master.nix sources.nix-master) ];
  },
  # The digest `nixImage.tagRelease` printed, for `kubenixRelease`. Only the
  # release job passes it, with `--argstr`.
  releaseDigest ? null,
}:
let
  nixkubePkgs = pkgs.appendOverlays [
    (final: prev: { nixkubeSources = sources; })
    (import ./pkgs)
  ];
  internal = rec {
    pkgs = nixkubePkgs;
    inherit sources;
    inherit (pkgs) lib;

    # This repository's Python projects, built by pyproject.nix rather than by
    # nixpkgs' Python builders. nix/python-set.nix says why. Issue #50.
    inherit (pkgs) pythonSet;
    pythonTests = import ./nix/tests.nix { inherit lib pkgs pythonSet; };

    inherit ((import sources.easykubenix { inherit pkgs sources; }).lib) easykubenix;

    kubenixApply = kubenixInstance { };

    # The manifest a release publishes: `kubenixApply`, with the init image
    # pinned by the digest of its index rather than named by a tag (#825).
    kubenixRelease =
      assert lib.assertMsg (
        releaseDigest != null
      ) "kubenixRelease needs --argstr releaseDigest sha256:...";
      kubenixInstance {
        module.nixkube.images.nix = "${nixImage.repo}/nix@${releaseDigest}";
      };

    # The two CI deployments as module lists, because each one is deployed
    # twice: once as itself, and once by a guest test that adds a single
    # setting. Naming the list is what stops the guest's copy drifting from
    # what CI deploys -- see `kubenixCIGuest` below.
    ciModules = {
      one = [
        ./kubenix/ci
        {
          nixkube.systems = {
            x86_64-linux = true;
            aarch64-linux = false;
          };
        }
      ];
      two = [
        ./kubenix/ci
        {
          nixkube.pynixd.enable = false;
          nixkube.systems = {
            x86_64-linux = true;
            aarch64-linux = false;
          };
        }
      ];
    };

    /*
      The same deployment, adapted to a guest.

      Two settings: nixkube's own image comes from this checkout rather than
      from ghcr.io, and pynixd's claim fits the guest's disk.
      ./nix/uml/ci-guest.nix carries the reason and the measurement for each.

      The rest is the list above, so this cannot become a second definition
      of what CI deploys.
    */
    kubenixCIGuest =
      modules:
      kubenixInstance {
        module.imports = modules ++ [ ./nix/uml/ci-guest.nix ];
      };

    kubenixCI1 = kubenixInstance { module.imports = ciModules.one; };
    # Without pynixd; `ciTest` deploys it. Disables aarch64-linux to avoid
    # needing cross-compilation support.
    kubenixCI2 = kubenixInstance { module.imports = ciModules.two; };
    # Separate instance for test workload Jobs, deployed after infrastructure
    # is fully rolled out so CSI and NRI are ready before pods start.
    kubenixCITest = easykubenix {
      inherit pkgs sources;
      modules = [
        ./kubenix
        ./kubenix/ci/test-workloads.nix
        {
          _module.args.sources = sources;
        }
        {
          ekn.environment = "nixkube-test";
          nixkube.enable = false;
        }
      ];
    };

    kubenixLocal = kubenixInstance {
      module.imports = [
        ./kubenix/ci
        (
          { config, ... }:
          {
            kluctl.preDeployScript = # bash
              ''
                expected_context="kind"
                current_context=$(kubectl config current-context)

                if [[ "$current_context" != *"$expected_context" ]]; then
                    echo "Warning: Current context is $current_context, not *$expected_context"* >&2
                    read -rp "Continue anyway? [y/N] " confirm
                    if [[ ! "$confirm" =~ ^[Yy]$ ]]; then
                        echo "Aborted." >&2
                        exit 1
                    fi
                fi
                cachix push nixkube ${config.internal.manifestJSONFile}
              '';
            nixkube.pynixd.enable = true;
            nixkube.discardStringContext = false;
          }
        )
      ];
    };
    kubenixPush = kubenixInstance {
      module.config = {
        nixkube.discardStringContext = false;
        nixkube.systems = {
          ${builtins.currentSystem} = true;
        };
      };
    };
    kubenixPushBoth = kubenixInstance {
      module.config = {
        nixkube.discardStringContext = false;
        nixkube.systems = {
          x86_64-linux = true;
          aarch64-linux = true;
        };
      };
    };
    # One rendered object by name, so a test forces only its object checks.
    renderedObject =
      instance: name:
      lib.findFirst (
        object: object.metadata.name == name
      ) (throw "no rendered object ${name}") instance.config.kubernetes.generated;
    # The pynixd settings a workload's pod template carries (nix/pod-config.nix). A build pod template names store
    # paths; a check reads the settings only.
    podConfig = import ./nix/pod-config.nix { inherit lib; };
    templateSettings =
      workload:
      builtins.fromJSON (
        builtins.unsafeDiscardStringContext
          workload.spec.template.metadata.annotations.${podConfig.annotation}
      );
    kubenixInstance =
      {
        module ? { },
      }:
      easykubenix {
        inherit pkgs sources;
        modules = [
          module
          ./kubenix
          {
            _module.args.sources = sources;
          }
          {
            config = {
              # Disabled by default so you can include the module in an easykubenix project
              nixkube.enable = true;
              # The architecture rendering the manifest, which is this
              # evaluation's own. The module cannot ask for it: `hostSystem`
              # has to stay answerable under `--pure-eval`, and this file is
              # the impure entry point where `system` is already a parameter.
              nixkube.hostSystem = system;
              # A builder pod runs no Nix daemon and sandboxes under the build pods' seccomp profile, which
              # `buildPods.enable` installs. `builds = false` keeps central's build pod stores off.
              nixkube.buildPods = {
                enable = lib.mkDefault true;
                builds = lib.mkDefault false;
              };
              # Allow easily adding your pubkeys to the cache
              nixkube.pynixd.authorizedKeys = lib.pipe (lib.filesystem.listFilesRecursive ./keys) [
                (lib.filter (name: lib.hasSuffix ".pub" name))
                (lib.map (name: builtins.readFile name))
                (lib.map (key: lib.trim key))
              ];
            };
          }
        ];
      };

    push =
      pkgs.writeScriptBin "push" # bash
        ''
          #! ${pkgs.runtimeShell}
          export PATH=${lib.makeBinPath [ pkgs.cachix ]}:$PATH
          # ${lib.concatStrings (lib.attrValues sources)}
          #
          # The runtime closure, and not the derivation closure with its outputs.
          #
          # `-qR --include-outputs` on the .drv uploads every build-time
          # dependency's output as well: compilers, sources, intermediate
          # results. A node needs none of them. That was there to speed up
          # rebuilds while nixkube carried a patched Nix, and nixkube no longer
          # overrides Nix at all, so the reason has gone.
          #
          # Measured on the aarch64 side, which is where the cost showed:
          #
          #   derivation closure   1270 paths   1197 absent from cachix   4.91 GiB
          #   runtime closure       328 paths    298 absent               1.37 GiB
          #
          # cachix compresses each path with zstd on the runner. Five gigabytes
          # of that on a 4-core arm runner is what "the hosted runner lost
          # communication with the server ... starves it for CPU/Memory" looks
          # like, and build-arm64 died that way twice. amd64 never did, because
          # its build-time outputs went to cachix over months of runs and were
          # skipped. See issue #21.
          nix-store -qR ${kubenixPush.deploymentScript} | cachix push nixkube
        '';

    # Push environments for both x86_64-linux and aarch64-linux to cachix.
    #
    # Needs a machine that can build both, so it is a hand-run script and not a
    # CI step: CI builds each architecture on a runner of that architecture
    # instead (`build-amd64`, `build-arm64`), which is what `push` above is for.
    # Point it at your own ssh builder if you need it.
    push-env =
      pkgs.writeScriptBin "push-env" # bash
        ''
          #! ${pkgs.runtimeShell}
          export PATH=${lib.makeBinPath [ pkgs.cachix ]}:$PATH
          # ${lib.concatStrings (lib.attrValues sources)}
          # The runtime closure, for the reason given on `push` above.
          nix-store -qR ${kubenixPushBoth.deploymentScript} | cachix push nixkube
        '';

    # Publish both `nix:` images and the multi-arch manifest, by hand.
    #
    # `build-arm64` cannot do this. It stalls part-way through substituting from
    # cachix, on a warm cache and a clean runner, and issue #21 has the
    # elimination list. Until that is understood, this is how a `nix:` tag gets
    # published, and it takes about two minutes.
    #
    # Needs a machine that can build both architectures, exactly like `push-env`.
    # Point Nix at a builder for the one it cannot do itself:
    #
    #   nix run --file . internal.push-images --builders "@$HOME/tmp/builders"
    #
    # REPO_USERNAME and REPO_TOKEN must be set, and the token needs
    # `write:packages`. A `gh` token does not have that by default:
    #
    #   gh auth refresh -s write:packages
    #   REPO_USERNAME=<user> REPO_TOKEN="$(gh auth token)" nix run --file . internal.push-images
    #
    # The manifest step needs both per-architecture tags to exist already, which
    # is why they are pushed first and in order.
    push-images = pkgs.writeShellApplication {
      name = "push-images";
      text = ''
        : "''${REPO_USERNAME:?set REPO_USERNAME}"
        : "''${REPO_TOKEN:?set REPO_TOKEN, with write:packages}"
        ${lib.getExe' nixImage.pushArch.x86_64-linux "push-nix-x86_64-linux"}
        ${lib.getExe' nixImage.pushArch.aarch64-linux "push-nix-aarch64-linux"}
        ${lib.getExe' nixImage.pushManifest "push-nix-manifest"}
      '';
    };

    # The options of the first CI instance, for the options page.
    optionsJson = import ./nix/shared/options-json.nix { inherit pkgs sources; } {
      source = "nixkube";
      options = "self.internal.kubenixCI1.options";
      inherit system;
    };

    # Evaluate the hostPath+subPath check against a container that has no
    # volumeMounts at all.
    #
    # easykubenix renders through typed submodules whose optional fields default
    # to null, so such a container has `volumeMounts = null`, not a missing
    # attribute. `x or [ ]` does not catch that, and the assertion crashed on a
    # consumer tree with "expected a list but found null".
    #
    # Every container nixkube declares has volumeMounts, so none of the six
    # instances above can produce the shape. This attribute does, on purpose.
    /*
      `metrics.podMonitor` emits one object, and turns the other path off.

      The two discovery mechanisms are mutually exclusive in practice and the
      failure is silent both ways round: an operator ignores the
      `prometheus.io/*` annotations, so a cluster with only those scrapes
      nothing and looks configured; a cluster with both scrapes every pod twice.

      The named port matters as much as the object. A PodMonitor selecting
      `port = "metrics"` against a container that declares no such name is
      accepted by the apiserver and scrapes nothing. Issue #40.
    */
    metricsPodMonitorShape =
      let
        render =
          podMonitor:
          (kubenixInstance {
            module = {
              nixkube.metrics.podMonitor = podMonitor;
            };
          }).config;
        off = render false;
        on = render true;
        nsOf = cfg: cfg.kubernetes.resources.nixkube;
        podOf = cfg: (nsOf cfg).DaemonSet.nix-node.spec.template;
        nodeContainer = cfg: lib.head (lib.filter (c: c.name == "nix-node") (podOf cfg).spec.containers);
        annotated = cfg: (podOf cfg).metadata.annotations ? "prometheus.io/scrape";
        monitor = (nsOf on).PodMonitor.nixkube;
      in
      assert !((nsOf off) ? PodMonitor);
      assert (nsOf on) ? PodMonitor;
      assert annotated off;
      assert !(annotated on);
      assert monitor.spec.selector.matchLabels."app.kubernetes.io/component" == "node";
      assert (lib.head monitor.spec.podMetricsEndpoints).port == "metrics";
      # The endpoint names a port, so a port of that name has to exist.
      assert lib.any (p: p.name == "metrics") (nodeContainer on).ports;
      pkgs.runCommand "metrics-podmonitor-shape" { } "echo ok > $out";

    /*
      The same shape for the pynixd pods, which are not node pods.

      `daemonset.nix`'s PodMonitor selects `component = node`, so it never
      reaches the controller or a builder. Both serve `/metrics` on the same
      aiohttp server that answers `/healthz`, and `http_metrics_no_auth`
      defaults true, so the endpoint is readable. Without these two objects it
      is readable and nothing reads it.

      The port is named `http` here and `metrics` on a node, because pynixd
      serves the binary cache, the health probe and the metrics on one port.
      The endpoint names it, so a port of that name has to exist on the
      container.
    */
    pynixdPodMonitorShape =
      let
        render =
          podMonitor:
          (kubenixInstance {
            module = {
              nixkube.pynixd.enable = true;
              nixkube.metrics.podMonitor = podMonitor;
            };
          }).config;
        off = render false;
        on = render true;
        nsOf = cfg: cfg.kubernetes.resources.nixkube;
        podOf = cfg: (nsOf cfg).StatefulSet.pynixd.spec.template;
        pynixdContainer = cfg: lib.head (lib.filter (c: c.name == "pynixd") (podOf cfg).spec.containers);
        annotated = cfg: (podOf cfg).metadata.annotations ? "prometheus.io/scrape";
        monitors = (nsOf on).PodMonitor;
      in
      assert !((nsOf off) ? PodMonitor);
      assert annotated off;
      assert !(annotated on);
      assert monitors ? pynixd;
      # A builder is a separate object: it is short-lived, and mixing it with
      # the controller's series would hide which one stopped answering.
      assert monitors ? pynixd-builder;
      assert monitors.pynixd.spec.selector.matchLabels."app.kubernetes.io/component" == "pynixd";
      assert (lib.head monitors.pynixd.spec.podMetricsEndpoints).port == "http";
      assert lib.any (p: p.name == "http") (pynixdContainer on).ports;
      pkgs.runCommand "pynixd-podmonitor-shape" { } "echo ok > $out";

    /*
      Both pynixd config maps bind every interface, not IPv4 alone.

      The probes are `httpGet` on the HTTP port. A single-stack IPv6 cluster
      gives the Pod one v6 address, the kubelet dials that, and an
      IPv4-only bind answers ECONNREFUSED -- the probe never passes and the
      container restarts for ever. Measured on nixlab2: 61 failures in 14
      minutes, with `0.0.0.0:8080` and `:::22` held by the same process.

      Asserted on the rendered `config.json` rather than on the option,
      because that string is what the container reads. `pynixd` defaults
      both to the same value now; these lines are what keeps a deployment
      right against an image that does not.
    */
    /*
      `buildPods.enable` puts the PriorityClass on the cluster and tells each
      node to hold the seccomp profile; off, neither. The env value is also
      what rolls the DaemonSet on a toggle, since nixkube reconciles the
      profile only at start. nixidae/nixidae#1560.
    */
    buildPodsToggle =
      let
        instance =
          module:
          (kubenixInstance {
            inherit module;
          }).config;
        # `builds` stated: `kubenixInstance` defaults it off.
        builds = enable: {
          nixkube.buildPods = {
            inherit enable;
            builds = true;
          };
        };
        render = enable: (instance (builds enable)).kubernetes.resources;
        settings = module: (instance module).nixkube.pynixd.controller.settings;
        off = render false;
        on = render true;
        storesOn = (settings (builds true)).stores;
        templatesOn = (settings (builds true)).provisioning.kubernetes.templates;
        storesOff = (settings (builds false)).stores or { };
        storesNoBuilds =
          (settings {
            nixkube.buildPods = {
              enable = true;
              builds = false;
            };
          }).stores or { };
        podStores =
          stores: lib.filterAttrs (_: store: (store.type or "") == "kubernetes-build-pods") stores;
        nodeEnv =
          resources:
          let
            pod = resources.nixkube.DaemonSet.nix-node.spec.template;
            node = lib.head (lib.filter (c: c.name == "nix-node") pod.spec.containers);
          in
          lib.listToAttrs (map (e: lib.nameValuePair e.name (e.value or null)) node.env);
        containerNamed = name: containers: lib.findFirst (c: c.name == name) null containers;
        probeOf =
          resources:
          containerNamed "userns-probe" resources.nixkube.DaemonSet.nix-node.spec.template.spec.containers;
        sandboxOf = system: containerNamed "sandbox" templatesOn."buildpods-${system}".pod.spec.containers;
        priority = on.none.PriorityClass.pynixd-build;
        nested = on.none.PriorityClass.pynixd-build-nested;
        builderPod = resources: resources.nixkube.PodTemplate.nixkube-builder.template.spec;
        builderOf = resources: containerNamed "pynixd" (builderPod resources).containers;
        builderWith = enable: (instance (builds enable)).nixkube.pynixd.builder;
        # No Nix daemon, and nothing of the local store that the toggle changes.
        noDaemon = {
          type = "local-socket";
          managed = true;
        };
      in
      assert !(off.none ? PriorityClass);
      assert priority.value == -2;
      assert priority.preemptionPolicy == "Never";
      # Above the build pods it may wait on, below every ordinary pod.
      assert priority.value < nested.value && nested.value < 0;
      assert nested.preemptionPolicy == "PreemptLowerPriority";
      # With the build pods' seccomp profile, a builder sandboxes; it runs no Nix daemon.
      assert (builderWith true).settings.stores.local == noDaemon;
      assert (builderWith true).nixConfig.settings.build-users-group == "nixbld";
      assert
        (builderOf on).securityContext.seccompProfile.localhostProfile == "nixkube/pynixd-builder.json";
      assert (builderPod on).nodeSelector."nixkube/userns" == "true";
      assert (builderWith false).settings.stores.local == noDaemon;
      assert (nodeEnv off).BUILD_PODS_ENABLED == "false";
      assert (nodeEnv on).BUILD_PODS_ENABLED == "true";
      # One store and one template per system, and none while off or with builds off.
      assert
        lib.attrNames (podStores storesOn) == [
          "buildpods-aarch64-linux"
          "buildpods-x86_64-linux"
        ];
      # The NRI store's template first: a node whose plugin labels it takes it, any other the CSI one.
      assert
        storesOn.buildpods-aarch64-linux.templates == [
          "buildpods-aarch64-linux-nri-store"
          "buildpods-aarch64-linux"
        ];
      assert
        let
          nri = templatesOn.buildpods-x86_64-linux-nri-store.pod;
          csi = templatesOn.buildpods-x86_64-linux.pod;
        in
        nri.metadata.annotations."nixkube.nixidae.org/store-volume" == "store"
        && nri.spec.nodeSelector."nixkube/nri-store" == "true"
        && !(lib.any (v: v ? csi) nri.spec.volumes)
        && lib.any (v: v.name == "store" && v ? emptyDir) nri.spec.volumes
        && lib.all (c: !(lib.any (m: m.name == "nix") c.volumeMounts)) nri.spec.containers
        && map (c: c.name) nri.spec.containers == map (c: c.name) csi.spec.containers;
      assert templatesOn.buildpods-aarch64-linux.pod.spec.nodeSelector."kubernetes.io/arch" == "arm64";
      assert templatesOn.buildpods-x86_64-linux.pod.spec.nodeSelector."kubernetes.io/arch" == "amd64";
      # The probe labels a node as a build pod's sandbox container would meet it, and the pods select on it.
      assert probeOf off == null;
      assert (probeOf on).securityContext == (sandboxOf "x86_64-linux").securityContext;
      assert (probeOf on).securityContext.seccompProfile.type == "Localhost";
      assert templatesOn.buildpods-x86_64-linux.pod.spec.nodeSelector."nixkube/userns" == "true";
      # The build runs in the sandbox container: it takes the pod's requests, which central sizes up to these.
      assert templatesOn.buildpods-x86_64-linux.build_container == "sandbox";
      assert (sandboxOf "x86_64-linux").resources.requests.memory == "1Gi";
      assert storesOn.buildpods-x86_64-linux.pod_cores == 8;
      assert storesOn.buildpods-x86_64-linux.cpu_share == 1;
      assert storesOn.buildpods-x86_64-linux.pod_memory_bytes == 16 * 1024 * 1024 * 1024;
      # A wave of build pods spreads over the nodes, and still lands on a full cluster. The selector is a label
      # pynixd puts on each build pod (`BuildPodOwner.labels`).
      assert
        templatesOn.buildpods-x86_64-linux.pod.spec.topologySpreadConstraints == [
          {
            maxSkew = 1;
            topologyKey = "kubernetes.io/hostname";
            whenUnsatisfiable = "ScheduleAnyway";
            labelSelector.matchLabels."pynixd.nixidae.org/build" = "true";
          }
        ];
      # The farm's store is the pod's own emptyDir, so its outputs count against the pod.
      assert
        let
          inherit (templatesOn.buildpods-x86_64-linux.pod.spec) volumes;
          farm = lib.findFirst (v: v.name == storesOn.buildpods-x86_64-linux.farm.volume) null volumes;
          disk = lib.findFirst (v: v.name == farm.csi.volumeAttributes.storeVolume) null volumes;
        in
        disk ? emptyDir && !(farm.csi.readOnly or false);
      # A digest names one content, so a pod skips the registry: kubelet pulls one image at a time on a node, and
      # each check holds the queue about 0.5 s (sg1). A tag moves, so it still pulls.
      assert lib.all (
        c: c.imagePullPolicy == "IfNotPresent"
      ) templatesOn.buildpods-x86_64-linux.pod.spec.containers;
      assert
        let
          tagged =
            (settings {
              imports = [ (builds true) ];
              nixkube.images.scratch = "ghcr.io/nixidae/nixkube/scratch:main";
            }).provisioning.kubernetes.templates;
        in
        lib.all (c: c.imagePullPolicy == "Always") tagged.buildpods-x86_64-linux.pod.spec.containers;
      assert podStores storesOff == { };
      assert !(off.nixkube ? NetworkPolicy);
      assert
        on.nixkube.NetworkPolicy.nixkube-build-pods.spec.podSelector.matchLabels == {
          "pynixd.nixidae.org/build" = "true";
        };
      assert podStores storesNoBuilds == { };
      # Without pynixd and its build pod stores, no part of central's StatefulSet or Service is left behind:
      # kluctl refused the empty ones the CI deployment carried.
      assert
        let
          ns =
            (instance {
              nixkube.pynixd.enable = false;
              nixkube.buildPods = {
                enable = true;
                builds = false;
              };
            }).kubernetes.resources.nixkube;
        in
        !(ns.StatefulSet or { } ? pynixd) && !(ns.Service or { } ? pynixd);
      # The runner's RBAC and policy come beside central's, not in their place.
      assert
        let
          ns =
            (instance {
              nixkube.buildPods = {
                enable = true;
                builds = true;
                runner = true;
              };
            }).kubernetes.resources.nixkube;
        in
        ns.Role ? nixkube-build-pods
        && ns.Role ? nixkube-build-pod
        && ns.RoleBinding ? nixkube-build-pods
        && ns.NetworkPolicy ? nixkube-build-pods
        && ns.NetworkPolicy ? nixkube-build-pod-runner;
      # The runner's template comes last. The pod names its runner and shell, and the runner mounts each file
      # the controller writes.
      assert
        let
          both = settings {
            nixkube.buildPods = {
              enable = true;
              builds = true;
              runner = true;
            };
          };
          inherit (both.provisioning.kubernetes.templates.buildpods-x86_64-linux-nri) pod;
          runner = containerNamed "runner" pod.spec.containers;
          controller = containerNamed "pynixd" pod.spec.containers;
        in
        both.stores.buildpods-x86_64-linux.templates == [
          "buildpods-x86_64-linux-nri-store"
          "buildpods-x86_64-linux"
          "buildpods-x86_64-linux-nri-runner"
          "buildpods-x86_64-linux-nri"
        ]
        && pod.metadata.annotations."nixkube.nixidae.org/build-sandbox" == "runner"
        && lib.hasPrefix "/nix/store/" pod.metadata.annotations."nixkube.nixidae.org/build-shell"
        && pod.spec.nodeSelector."nixkube/userns" == "false"
        && pod.spec.nodeSelector."nixkube/build-runner" == "true"
        && lib.head pod.spec.containers == controller
        && controller ? lifecycle.postStart
        && runner.resources.requests.cpu == "1"
        # Fail closed: only nixkube's NRI plugin gives the runner a store, and no container gets a token unasked.
        && pod.metadata.annotations."nixkube.nixidae.org/build-farm" == "nix"
        && !pod.spec.automountServiceAccountToken
        && lib.any (
          m: m.mountPath == "/var/run/secrets/kubernetes.io/serviceaccount"
        ) controller.volumeMounts
        && lib.any (m: m.mountPath == "/nix") controller.volumeMounts
        &&
          map (m: m.mountPath) runner.volumeMounts == [
            "/build"
            "/etc/passwd"
            "/etc/group"
            "/etc/hosts"
            "/etc/nsswitch.conf"
          ];
      pkgs.runCommand "build-pods-toggle" { } "echo ok > $out";

    /*
      The builder on each node takes no privilege and no critical class, and the pod that asks the scheduler for its
      builds' memory is another one, which goes first. nixidae/nixidae#1544.
    */
    nodeBuildersShape =
      let
        instance = enable: instanceWith { inherit enable; };
        instanceWith =
          nodeBuilders:
          (kubenixInstance {
            module.nixkube = {
              buildPods = {
                enable = true;
                builds = true;
              };
              nodeBuilders = {
                enable = true;
              }
              // nodeBuilders;
              node.tolerations = [ control ];
            };
          }).config;
        control = {
          key = "node-role.kubernetes.io/control-plane";
          operator = "Exists";
        };
        inherit (instance false) kubernetes;
        off = kubernetes.resources;
        on = (instance true).kubernetes.resources;
        names = resources: lib.attrNames resources.nixkube.DaemonSet;
        added = lib.subtractLists (names off) (names on);
        pod = name: on.nixkube.DaemonSet.${name}.spec.template.spec;
        builder = pod "nixkube-node-builder";
        room = pod "nixkube-node-builder-room";
        nodeMemory = lib.head builder.initContainers;
        builderAnnotations = on.nixkube.DaemonSet.nixkube-node-builder.spec.template.metadata.annotations;
        containers = spec: spec.containers ++ spec.initContainers or [ ];
        priority = name: on.none.PriorityClass.${name}.value;
        config = templateSettings on.nixkube.DaemonSet.nixkube-node-builder;
        inherit (config.stores.local) pressure;
        ownVolume = (instanceWith { volume.size = "60Gi"; }).kubernetes.resources.nixkube;
        ownVolumePod = ownVolume.DaemonSet.nixkube-node-builder.spec.template.spec;
        ownVolumeConfig = templateSettings ownVolume.DaemonSet.nixkube-node-builder;
        volume = name: lib.findFirst (v: v.name == name) { } ownVolumePod.volumes;
        settings = enable: (instance enable).nixkube.pynixd.controller.settings;
        central = settings true;
        podStore = enable: (settings enable).stores.buildpods-x86_64-linux;
      in
      assert
        added == [
          "nixkube-node-builder"
          "nixkube-node-builder-room"
        ];
      assert lib.all (c: !(c.securityContext.privileged or false)) (
        containers builder ++ containers room
      );
      # A capability that it does not name is one that it does not have.
      assert (lib.head builder.containers).securityContext.capabilities.drop == [ "ALL" ];
      # The container that frees memory of all pods is not the one that builds, and that one writes neither its socket's
      # directory nor its program. It outlives the last build of a drained builder. nixidae/security#87.
      assert
        nodeMemory.restartPolicy == "Always"
        && nodeMemory.securityContext.capabilities == { drop = [ "ALL" ]; }
        && !(nodeMemory.resources ? limits);
      assert
        builderAnnotations."nixkube.nixidae.org/node-memory" == nodeMemory.name
        && builderAnnotations."nixkube.nixidae.org/delegate-cgroup" == (lib.head builder.containers).name;
      assert lib.any (
        mount: mount.readOnly or false && lib.hasPrefix "${mount.mountPath}/" pressure.machine_memory_socket
      ) (lib.head builder.containers).volumeMounts;
      assert lib.all (mount: mount.name != "node-memory-env") (lib.head builder.containers).volumeMounts;
      assert !(lib.any (v: v ? hostPath) (builder.volumes ++ room.volumes));
      assert !(builder.hostPID or false) && !(builder.hostNetwork or false);
      # An ordinary pod (0) preempts the room first, then a build pod, then the builder with all of its builds.
      assert
        priority room.priorityClassName < priority "pynixd-build"
        && priority "pynixd-build" < priority builder.priorityClassName
        && priority builder.priorityClassName < 0;
      assert config.stores.local.pressure.memory_floor_mb == 2048;
      # Its builds take what the node's other work leaves. The disk only with a file system of its own.
      assert pressure.yield_cpu && pressure.others_cgroup == "/run/nixkube/kubepods";
      assert pressure.swap_hold == { };
      assert pressure.yield_disk_ms == null && ownVolumeConfig.stores.local.pressure.yield_disk_ms == 2;
      assert
        (volume "nix-store").ephemeral.volumeClaimTemplate.spec.resources.requests.storage == "60Gi"
        && (volume "nix-seed").csi.driver == "nixkube";
      # It gives up old paths before the kubelet evicts a pod for the disk, 90 % by default.
      assert
        config.stores.local.gc_max_age != null
        && config.stores.local.gc_target_usage < config.gc_high_watermark
        && config.gc_high_watermark < 0.85;
      assert config.stores.local.pressure.pod_request.container == (lib.head room.containers).name;
      # It asks the API to resize the placeholder. Its template has no token.
      assert builder.automountServiceAccountToken && !room.automountServiceAccountToken;
      # A builder that replaces another finds it by this label.
      assert
        config.stores.local.pressure.pod_request.builders == "app.kubernetes.io/component="
        + on.nixkube.DaemonSet.nixkube-node-builder.spec.template.metadata.labels."app.kubernetes.io/component";
      assert config.reverse_initiator.enabled;
      # central gives it no build on a node with another taint, and reads the node's name from the pod.
      assert config.reverse_initiator.node_tolerations == [ control ];
      # What a drained node waits for, and who may write it there.
      assert central.reverse_acceptor.node_drain_seconds == 600;
      assert
        central.provisioning.kubernetes.node_builds_annotation == "nixkube.nixidae.org/builds"
        && central.provisioning.kubernetes.reserved_label == "nixkube.nixidae.org/reserved"
        && central.provisioning.kubernetes.max_builds_label == "nixkube.nixidae.org/max-builds"
        && !(settings false).provisioning.kubernetes ? node_builds_annotation;
      assert lib.any (
        rule: lib.elem "nodes" rule.resources && lib.elem "patch" rule.verbs
      ) on.none.ClusterRole.nixkube.rules;
      assert lib.any (e: e.name == "KUBE_NODE_NAME") (lib.head builder.containers).env;
      # It dials a port of the Service. `haPairRoutesEveryPort` holds the slice of an HA pair to those ports.
      assert lib.any (
        port: port.port == config.reverse_initiator.acceptor_port
      ) on.nixkube.Service.${config.reverse_initiator.acceptor_host}.spec.ports;
      # A pod is no overflow of a busy builder: it takes memory that other pods use and did not ask for.
      assert (podStore true).last_resort && (podStore true).limit_memory;
      assert !(podStore false).last_resort && !(podStore false).limit_memory;
      # The next pod starts beside the one that still builds.
      assert
        on.nixkube.DaemonSet.nixkube-node-builder.spec.updateStrategy.rollingUpdate == {
          maxSurge = 1;
          maxUnavailable = 0;
        };
      # The account of a pod that runs builds reads no Secret.
      assert lib.all (
        rule: !(lib.elem "secrets" rule.resources)
      ) on.nixkube.Role.nixkube-node-builder.rules;
      assert central.builder-max == 0;
      pkgs.runCommand "node-builders-shape" {
        config = builtins.unsafeDiscardStringContext (builtins.toJSON config);
        passAsFile = [ "config" ];
        nativeBuildInputs = [ pkgs.pynixd-nixkube.venv ];
      } "python3 ${./nix/check_builder_settings.py} $configPath > $out";

    /*
      A node builder on the host's store is privileged. So it has one path of the host, no process of it, and nothing that
      deletes from that store. nixidae/nixidae#2310.
    */
    nodeBuildersOnHostShape =
      let
        instance =
          nixkube:
          (kubenixInstance {
            module.nixkube = lib.recursiveUpdate {
              hostStore.enable = true;
              buildPods = {
                enable = true;
                builds = true;
              };
              nodeBuilders = {
                enable = true;
                hostStore.enable = true;
              };
            } nixkube;
          }).config;
        resources = nixkube: (instance nixkube).kubernetes.resources.nixkube.DaemonSet;
        on = resources { };
        builder = on.nixkube-node-builder.spec.template.spec;
        main = lib.head builder.containers;
        config = templateSettings on.nixkube-node-builder;
        hostPaths = map (v: v.hostPath.path) (lib.filter (v: v ? hostPath) builder.volumes);
        mountOf =
          path: lib.findFirst (m: m.mountPath == path) (throw "no mount at ${path}") main.volumeMounts;
        withVolume = resources { nodeBuilders.volume.size = "20Gi"; };
        withVolumePod = withVolume.nixkube-node-builder.spec.template.spec;
        refused =
          nixkube: text:
          lib.any (a: !a.assertion && lib.hasInfix text a.message) (instance nixkube).assertions;
        # What the host check of the node pod on the host's store gets, or null.
        startIdOf =
          nixkube:
          let
            commands = lib.concatMap (
              d: map (c: c.command or [ ]) (d.spec.template.spec.initContainers or [ ])
            ) (lib.attrValues (resources nixkube));
            check = lib.findFirst (
              c:
              lib.take 3 c == [
                "nixkube-host-check"
                "--mode"
                "host"
              ]
            ) (throw "no host check") commands;
          in
          if lib.length check == 3 then
            null
          else
            assert lib.elemAt check 3 == "--builder-start-id";
            lib.elemAt check 4;
      in
      assert main.securityContext == { privileged = true; };
      assert
        !(builder.hostPID or false) && !(builder.hostNetwork or false) && !(builder.hostIPC or false);
      assert hostPaths == [ "/nix" ];
      # A mount that a build makes must not reach the host.
      assert !((mountOf "/nix") ? mountPropagation) && !((mountOf "/nix") ? subPath);
      # What it runs is on the volume that nixkube roots, and nothing of it is written below the host's /nix.
      assert lib.head main.command == "/nixkube/var/result/bin/tini" && (mountOf "/nixkube").readOnly;
      assert lib.all (m: m.mountPath == "/nix" || !lib.hasPrefix "/nix/" m.mountPath) main.volumeMounts;
      assert config.stores.local.nix_config.build_dir == (mountOf "/build").mountPath + "/nix";
      # The node pod's pynixd, where there is one, raises the database's version. The builder waits for that unready.
      assert lib.all
        (
          server:
          (templateSettings (resources { node.storeServer = server; }).nixkube-node-builder)
          .stores.local.migrate == (server == "nix-daemon")
        )
        [
          "nix-daemon"
          "pynixd-daemonless"
        ];
      assert main.readinessProbe.httpGet.path == "/readyz";
      assert
        main.livenessProbe.httpGet.path == "/healthz" && main.startupProbe.httpGet.path == "/healthz";
      assert
        builder.nodeSelector == {
          "nixkube/host" = "nixos";
          "nixkube/host-builder" = "true";
        };
      # The node pod compares the value that the builder uses, wherever it is set.
      assert startIdOf { } == "872415232";
      assert config.stores.local.nix_config.start_id == 872415232;
      assert startIdOf { pynixd.builder.nixConfig.settings.start-id = 1000000; } == "1000000";
      assert
        startIdOf {
          pynixd.builder.nixConfig.settings.start-id = 1000000;
          nodeBuilders.settings.stores.local.nix_config.start_id = 2000000;
        } == "2000000";
      assert startIdOf { nodeBuilders.enable = false; } == null;
      assert startIdOf { nodeBuilders.hostStore.enable = false; } == null;
      assert lib.all (v: v.emptyDir ? sizeLimit) (lib.filter (v: v ? emptyDir) builder.volumes);
      assert on.nixkube-node-builder-room.spec.template.spec.nodeSelector == builder.nodeSelector;
      assert config.stores.local.pressure.yield_disk_ms == null;
      assert config.stores.local.pressure.builds_parent == null;
      assert
        let
          own =
            templateSettings
              (resources { nodeBuilders.hostStore.buildCgroup = "/sys/fs/cgroup/a"; }).nixkube-node-builder;
        in
        own.stores.local.pressure.builds_parent == "/sys/fs/cgroup/a"
        && own.stores.local.pressure.memory_floor_mb == 2048;
      assert (templateSettings withVolume.nixkube-node-builder).stores.local.pressure.yield_disk_ms == 2;
      assert
        (lib.findFirst (v: v.name == "build") { } withVolumePod.volumes)
        .ephemeral.volumeClaimTemplate.spec.resources.requests.storage == "20Gi"
        # Nothing fills a store there: it is the host's.
        && map (c: c.name) withVolumePod.initContainers == [ "node-memory" ];
      assert refused {
        hostStore.enable = false;
      } "nodeBuilders.hostStore.enable needs nixkube.hostStore.enable";
      assert refused {
        pynixd.controller.settings.stores.local = {
          type = "local-socket";
          enforce_sandbox = false;
        };
      } "refuses enforce_sandbox = false";
      assert refused {
        nodeBuilders.settings.stores.local.enforce_sandbox = false;
      } "refuses enforce_sandbox = false";
      assert refused {
        buildPods.podSettings.stores.local.enforce_sandbox = false;
      } "refuses enforce_sandbox = false";
      assert refused {
        nodeBuilders.settings.stores.local.require_own_proc = false;
      } "refuses require_own_proc = false";
      assert refused {
        nodeBuilders.settings.stores.local.gc_elsewhere = false;
      } "refuses require_own_proc = false";
      assert !(refused { } "refuses");
      pkgs.runCommand "node-builders-on-host-shape" {
        config = builtins.unsafeDiscardStringContext (builtins.toJSON config);
        passAsFile = [ "config" ];
        nativeBuildInputs = [ pkgs.pynixd-nixkube.venv ];
      } "python3 ${./nix/check_builder_settings.py} $configPath > $out";

    # Two programs that see each other's processes and give one uid to two builds end one of them (nixidae/nixidae#2387).
    builderJobsHaveIdsOfTheirOwn =
      let
        # The last line wins in nix.conf.
        conf =
          settings:
          lib.foldl'
            (
              seen: line:
              let
                words = lib.splitString " = " line;
              in
              if lib.length words == 2 then seen // { ${lib.head words} = lib.last words; } else seen
            )
            { }
            (
              lib.splitString "\n"
                (kubenixInstance {
                  module.nixkube = {
                    pynixd.enable = true;
                    pynixd.builder.nixConfig = { inherit settings; };
                  };
                }).config.kubernetes.resources.nixkube.ConfigMap.builder.data."nix.conf"
            );
      in
      assert (conf { }).auto-allocate-uids == "true";
      assert (conf { }).extra-experimental-features == "auto-allocate-uids";
      # After the 128 slots of Nix's default `start-id`.
      assert (conf { }).start-id == "880803840";
      assert (conf { start-id = 1000000; }).start-id == "9388608";
      assert (conf { start-id = "1000000"; }).start-id == "9388608";
      assert !(conf { auto-allocate-uids = false; } ? start-id);
      # A user's own line comes after nixkube's.
      assert
        lib.last (
          lib.filter (lib.hasPrefix "start-id = ") (
            lib.splitString "\n"
              (kubenixInstance {
                module.nixkube = {
                  pynixd.enable = true;
                  nixConfig.extraOptions = "start-id = 5";
                };
              }).config.kubernetes.resources.nixkube.ConfigMap.builder.data."nix.conf"
          )
        ) == "start-id = 5";
      pkgs.runCommand "builder-jobs-have-ids-of-their-own" { } "echo ok > $out";

    pynixdTakesEverySetting = import ./nix/settings-check-tests.nix {
      inherit lib pkgs kubenixInstance;
    };

    pynixdBindsEveryInterface =
      let
        resources =
          (kubenixInstance {
            module.nixkube.pynixd.enable = true;
          }).config.kubernetes.resources.nixkube;
        settings = name: builtins.fromJSON resources.ConfigMap.${name}.data."config.json";
        central = templateSettings resources.StatefulSet.pynixd;
      in
      assert central.http_host == "";
      assert central.ssh_host == "";
      assert (settings "builder-config").http_host == "";
      assert (settings "builder-config").ssh_host == "";
      pkgs.runCommand "pynixd-binds-every-interface" { } "echo ok > $out";

    /*
      The lease holder's EndpointSlice carries every port of the Services it steers, as the rendered settings say:
      a selector-less Service sends a port that the slice lacks nowhere. build-pods.nix adds `reverse`, which build
      pods dial.
    */
    haPairRoutesEveryPort =
      let
        resources =
          (kubenixInstance {
            module.nixkube = {
              buildPods = {
                enable = true;
                builds = true;
              };
              pynixd = {
                replicas = 2;
                loadBalancerPort = 2222;
                controller.settings.stores.local = {
                  bucket = { };
                  postgres.lease = { };
                };
              };
            };
          }).config.kubernetes.resources.nixkube;
        settings = templateSettings resources.StatefulSet.pynixd;
        inherit (settings.stores.local.postgres.lease) kubernetes;
        central = lib.findFirst (
          c: c.name == "pynixd"
        ) null resources.StatefulSet.pynixd.spec.template.spec.containers;
        named = lib.listToAttrs (map (p: lib.nameValuePair p.name p.containerPort) central.ports);
        steered = lib.concatMap (service: resources.Service.${service}.spec.ports) kubernetes.services;
      in
      assert
        kubernetes.services == [
          "pynixd"
          "pynixd-lb"
        ];
      assert lib.all (port: kubernetes.ports.${port.name} or null == named.${port.targetPort}) steered;
      assert kubernetes.ports.reverse or null == 2235;
      assert kubernetes.ports.ssh or null == 22;
      pkgs.runCommand "ha-pair-routes-every-port" { } "echo ok > $out";

    # The pods of an HA pair keep to two nodes when two can take them; a single central has no constraint.
    # A bucket central's init container reads the bucket as pynixd does: the same HOME, and the keys
    # `extraVolumeMounts` put in it (nixidae/nixidae#2243). Without them it seeds from its older image.
    bucketCentralInitReadsTheKey =
      let
        podSpec =
          (kubenixInstance {
            module.nixkube.pynixd = {
              extraVolumes.bucket-key.secret.secretName = "bucket-key";
              extraVolumeMounts.bucket-key.mountPath = "/data/var/nixkube/root/.aws";
              controller.settings.stores.local.bucket = {
                type = "s3-binary-cache";
                bucket = "nars";
                endpoint = "http://rgw";
              };
            };
          }).config.kubernetes.resources.nixkube.StatefulSet.pynixd.spec.template.spec;
        named = name: containers: lib.head (lib.filter (c: c.name == name) containers);
        envOf = c: lib.listToAttrs (map (e: lib.nameValuePair e.name (e.value or null)) c.env);
        init = named "appstarter-init" podSpec.initContainers;
        central = named "pynixd" podSpec.containers;
        keyAt = c: map (m: m.mountPath) (lib.filter (m: m.name == "bucket-key") c.volumeMounts);
      in
      assert keyAt init == [ "/data/var/nixkube/root/.aws" ];
      assert keyAt init == keyAt central;
      assert (envOf init).HOME == (envOf central).HOME;
      assert (envOf init).APPSTARTER_SUBSTITUTERS == "s3://nars?endpoint=http%3A%2F%2Frgw&trusted=1";
      pkgs.runCommand "bucket-central-init-reads-the-key" { } "echo ok > $out";

    haPairSpreadsOverNodes =
      let
        spread =
          replicas:
          (kubenixInstance {
            module.nixkube.pynixd = {
              inherit replicas;
              controller.settings.stores.local = lib.optionalAttrs (replicas > 1) {
                bucket = { };
                postgres.lease = { };
              };
            };
          })
          .config.kubernetes.resources.nixkube.StatefulSet.pynixd.spec.template.spec.topologySpreadConstraints
            or [ ];
        pair = spread 2;
      in
      assert spread 1 == [ ];
      assert lib.length pair == 1;
      assert (lib.head pair).topologyKey == "kubernetes.io/hostname";
      assert (lib.head pair).whenUnsatisfiable == "DoNotSchedule";
      pkgs.runCommand "ha-pair-spreads-over-nodes" { } "echo ok > $out";

    # Behind a pair, a builder and a build pod leave a silent holder one lease ttl after it went quiet.
    # A pod template's pynixd settings hold no PostgreSQL password, and fit the annotation limit (nix/pod-config.nix).
    podConfigRefusesSecrets =
      let
        holds =
          conninfo: annotations:
          lib.all (one: one.assertion) (
            podConfig.assertions "test" { stores.local.postgres = { inherit conninfo; }; } annotations
          );
        small = {
          a = "b";
        };
      in
      assert holds "host=db dbname=pynixd passfile=/etc/pgpass" small;
      assert holds "postgresql://pynixd@db/pynixd" small;
      assert !holds "host=db password=hunter2" small;
      assert !holds "password = hunter2 host=db" small;
      assert !holds "postgresql://pynixd:hunter2@db/pynixd" small;
      assert !holds "postgres://pynixd:hunter2@db/pynixd" small;
      assert !holds "host=db" { a = lib.strings.replicate (256 * 1024) "x"; };
      pkgs.runCommand "pod-config-refuses-secrets" { } "echo ok > $out";

    haBuildersLeaveASilentHolder =
      let
        instance =
          replicas:
          (kubenixInstance {
            module.nixkube = {
              nodeBuilders.enable = true;
              buildPods.builds = true;
              pynixd = {
                inherit replicas;
                controller.settings.stores.local = lib.optionalAttrs (replicas > 1) {
                  bucket = { };
                  postgres.lease.ttl = 9;
                };
              };
            };
          }).config;
        initiators =
          replicas:
          let
            resources = (instance replicas).kubernetes.resources.nixkube;
          in
          map (settings: settings.reverse_initiator or { }) [
            (builtins.fromJSON resources.ConfigMap.builder-config.data."config.json")
            (templateSettings resources.DaemonSet.nixkube-node-builder)
          ];
        # A build pod's file is a store path its template names (build-pods.nix).
        podFiles =
          replicas:
          lib.concatMap
            (
              template:
              map (env: env.value) (
                lib.filter (env: env.name == "PYNIXD_CONFIG") (
                  lib.concatMap (container: container.env or [ ]) template.pod.spec.containers
                )
              )
            )
            (
              lib.attrValues (instance replicas)
                .nixkube.pynixd.controller.settings.provisioning.kubernetes.templates
            );
      in
      assert lib.all (
        one: one.keepalive_interval == 3.0 && one.keepalive_count_max == 3 && one.reconnect_max_delay == 3.0
      ) (initiators 2);
      assert lib.all (one: !(one ? keepalive_interval)) (initiators 1);
      assert podFiles 2 != [ ] && podFiles 1 != [ ];
      pkgs.runCommand "ha-builders-leave-a-silent-holder" { nativeBuildInputs = [ pkgs.jq ]; } ''
        for file in ${toString (podFiles 2)}; do
          jq --exit-status '.reverse_initiator | .keepalive_interval == 3 and .keepalive_count_max == 3' "$file"
        done
        for file in ${toString (podFiles 1)}; do
          jq --exit-status '.reverse_initiator | has("keepalive_interval") | not' "$file"
        done
        echo ok > $out
      '';

    /*
      Only the node's nix.conf names a `store`.

      A pynixd pod runs no daemon at `/nix/var/nix/daemon-socket/socket`.
      pynixd builds there with no chroot, so a build reads the pod's
      `/etc/nix/nix.conf`, and its `store` wins over the `NIX_REMOTE` that a
      recursive-nix build gets. Measured on sg1 with `store = daemon`: every
      recursive-nix planner failed with "cannot connect to socket at
      '/nix/var/nix/daemon-socket/socket'".
    */
    onlyTheNodeNamesAStore =
      let
        resources =
          (kubenixInstance {
            module.nixkube.pynixd.enable = true;
          }).config.kubernetes.resources.nixkube;
        stores =
          name:
          lib.filter (lib.hasPrefix "store ") (
            lib.splitString "\n" resources.ConfigMap.${name}.data."nix.conf"
          );
      in
      assert stores "nix-node" == [ "store = daemon" ];
      assert stores "pynixd" == [ ];
      assert stores "builder" == [ ];
      pkgs.runCommand "only-the-node-names-a-store" { } "echo ok > $out";

    # `nixkube.nixConfig` reaches each nix.conf whole, and a role's own lines come after it: in nix.conf the last wins.
    sharedNixConfigReachesEveryPod =
      let
        inherit
          ((kubenixInstance {
            module.nixkube = {
              pynixd.enable = true;
              nixConfig.extraOptions = "keep-outputs = true";
              node.nixConfig.extraOptions = "keep-outputs = false";
            };
          }).config.kubernetes.resources.nixkube
          )
          ConfigMap
          ;
        lines =
          name:
          lib.filter (lib.hasPrefix "keep-outputs ") (lib.splitString "\n" ConfigMap.${name}.data."nix.conf");
      in
      assert
        lines "nix-node" == [
          "keep-outputs = true"
          "keep-outputs = false"
        ];
      assert lines "pynixd" == [ "keep-outputs = true" ];
      assert lines "builder" == [ "keep-outputs = true" ];
      pkgs.runCommand "shared-nix-config-reaches-every-pod" { } "echo ok > $out";

    # A pod that builds takes no lower sandbox by accident (nixidae/nixidae#2314).
    loweredSandboxRefused =
      let
        refused =
          module:
          map (a: a.message) (
            lib.filter (a: !a.assertion && lib.hasInfix "builds only in the sandbox" a.message)
              (kubenixInstance { inherit module; }).config.assertions
          );
        names = role: messages: lib.any (lib.hasPrefix "nixkube.${role}.nixConfig") messages;
        shared = refused { nixkube.nixConfig.settings.sandbox = "relaxed"; };
        node = refused {
          nixkube.node = {
            storeServer = "pynixd-daemonless";
            nixConfig.settings.sandbox = false;
          };
        };
        onPurpose = refused {
          nixkube.pynixd.builder = {
            nixConfig.settings.sandbox = false;
            settings.stores.local = {
              type = "local-socket";
              enforce_sandbox = false;
            };
          };
        };
      in
      assert refused { } == [ ];
      assert refused { nixkube.nixConfig.settings.sandbox = true; } == [ ];
      assert names "pynixd.controller" shared && names "pynixd.builder" shared;
      assert names "node" node && lib.length node == 1;
      assert onPurpose == [ ];
      pkgs.runCommand "lowered-sandbox-refused" { } "echo ok > $out";

    # Two modules that each set one of the node builders' settings.
    nodeBuilderSettingsMerge =
      let
        pressure = {
          swap_hold = null;
          yield_disk_ms = 10;
        };
        one = name: {
          nixkube.nodeBuilders.settings.stores.local.pressure.${name} = pressure.${name};
        };
        inherit
          ((kubenixInstance {
            module.imports = [
              {
                nixkube = {
                  buildPods.builds = true;
                  nodeBuilders.enable = true;
                };
              }
              (one "swap_hold")
              (one "yield_disk_ms")
            ];
          }).config.kubernetes.resources.nixkube
          )
          DaemonSet
          ;
        rendered =
          builtins.fromJSON
            DaemonSet.nixkube-node-builder.spec.template.metadata.annotations."nixkube/pynixd-config";
      in
      assert lib.intersectAttrs pressure rendered.stores.local.pressure == pressure;
      pkgs.runCommand "node-builder-settings-merge" { } "echo ok > $out";

    # The controllers read `nixkube.loggingConfig` at their start, from the file that `src/log_config.py` names.
    controllersReadTheLoggingConfig =
      let
        deployments =
          level:
          (kubenixInstance {
            module.nixkube = {
              nixosHost.enable = true;
              loggingConfig.loggers."nixkube.bundles".level = level;
            };
          }).config.kubernetes.resources.nixkube.Deployment;
        names = [
          "nixkube-bundles"
          "nixkube-nixos-rollout"
        ];
        template = level: name: (deployments level).${name}.spec.template;
        byName = name: lib.findFirst (entry: entry.name == name) { };
        readsIt =
          name:
          let
            inherit (template "INFO" name) spec;
          in
          (byName "nix-config" spec.volumes).configMap.name == "nix-node"
          && (byName "nix-config" (lib.head spec.containers).volumeMounts).mountPath == "/etc/nix";
        hash = level: name: (template level name).metadata.annotations.configHash;
      in
      assert lib.all readsIt names;
      assert lib.all (name: hash "INFO" name != hash "DEBUG" name) names;
      pkgs.runCommand "controllers-read-the-logging-config" { } "echo ok > $out";

    /*
      Every `appstarter-init` is exempt from NRI injection, and the exemption
      names it.

      Both pods run one, and both mount their store at `/nix-volume`, so the
      `/nix` check in `CreateContainer` covers neither. Neither can mount
      `/nix` instead: that shadows the image's own store, which is where
      `appstarter`'s fallback copy lives (issue #49).

      Without the annotation NRI reads `APPSTARTER_WANTED` out of the
      container's environment and realises those paths into the *node's* store
      through `fetch_packages`, which passes no `--store`. On the pynixd pod
      the only substituter for that closure is the pynixd this pod is starting.
      On the node it is the same store `appstarter init` is about to fill, so
      the injection does that work first and without the fallback. Measured on
      nixlab2: StartError 128 after nri-wait gave up. Issue #55, issue #27.

      The annotation keys on the container's name, so a rename breaks the
      exemption silently. This asserts the two agree, on both pods.
    */
    appstarterInitIsExemptFromInjection =
      let
        cfg = (kubenixInstance { module.nixkube.pynixd.enable = true; }).config;
        res = cfg.kubernetes.resources.nixkube;
        excluded = pod: name: pod.metadata.annotations."nixkube/${name}-exclude" or null == "true";
        hasInit = pod: lib.elem "appstarter-init" (map (c: c.name) pod.spec.initContainers);
        pynixdPod = res.StatefulSet.pynixd.spec.template;
        nodePod = res.DaemonSet.nix-node.spec.template;
      in
      assert hasInit pynixdPod;
      assert excluded pynixdPod "appstarter-init";
      # Both pods, for the same reason and not by symmetry. The node's
      # `/nix-volume` is its own store by hostPath, so injection there does
      # `appstarter init`'s work before it runs and without its fallback --
      # which is the only thing that rescues a node whose pynixd is down.
      assert hasInit nodePod;
      assert excluded nodePod "appstarter-init";
      # Neither main container is exempt. Both mount `/nix`, so
      # `CreateContainer` stands down for its own reason, and an annotation
      # here would hide a regression in that check.
      assert !(excluded pynixdPod "pynixd");
      assert !(excluded nodePod "nix-node");
      pkgs.runCommand "appstarter-init-is-exempt-from-injection" { } "echo ok > $out";

    /*
      `nixkube.hostStore.gc.enable` gives the host store's collection to the
      host DaemonSet's pynixd (#1684): its own config key, read by that
      DaemonSet alone, with the collector on and the host root set. The
      separate DaemonSet keeps the shared config, collector off. Without a
      host store or a daemonless pynixd, the option is refused.
    */
    hostStoreGcIsTheHostPodsOwn =
      let
        instance =
          gc:
          (kubenixInstance {
            module.nixkube = {
              hostStore.enable = true;
              hostStore.gc.enable = gc;
              node.storeServer = "pynixd-daemonless";
            };
          }).config;
        res = (instance true).kubernetes.resources.nixkube;
        data = res.ConfigMap.nix-node.data;
        node = ds: lib.head (lib.filter (c: c.name == "nix-node") ds.spec.template.spec.containers);
        envOf = ds: lib.listToAttrs (map (e: lib.nameValuePair e.name (e.value or null)) (node ds).env);
        host = builtins.fromJSON data."pynixd-host.json";
        shared = builtins.fromJSON data."pynixd.json";
        offData = (instance false).kubernetes.resources.nixkube.ConfigMap.nix-node.data;
        refused =
          (kubenixInstance {
            module.nixkube = {
              hostStore.gc.enable = true;
              node.storeServer = "pynixd-daemonless";
            };
          }).config;
      in
      assert (envOf res.DaemonSet.nix-node-host).PYNIXD_CONFIG == "/etc/nix/pynixd-host.json";
      assert (envOf res.DaemonSet.nix-node-separate).PYNIXD_CONFIG == "/etc/nix/pynixd.json";
      assert host.gc_enabled && host.stores.local.roots_host_root == "/host" && host.stores.local.managed;
      assert !shared.gc_enabled && !(shared.stores.local ? roots_host_root);
      assert !(offData ? "pynixd-host.json");
      assert lib.any (a: !a.assertion && lib.hasInfix "hostStore.gc.enable" a.message) refused.assertions;
      pkgs.runCommand "host-store-gc-is-the-host-pods-own" { } "echo ok > $out";

    /*
      `nixkube.hostStore.enable` splits the node DaemonSet in two, on the
      `nixkube/host` Node label. Issue #25.

      Off, there is one DaemonSet, as before. On, each DaemonSet's selector
      matches only its own pods: two DaemonSets whose selectors overlap each
      see the other's pods as theirs. The node affinities exclude each other,
      `nixkube-host-check` runs first with its own DaemonSet's mode, and the
      host DaemonSet mounts nothing under `hostMountPath`, so a NixOS node
      never gets the separate store from it.
    */
    hostStoreSplitsTheNodeDaemonSet =
      let
        render = enable: (kubenixInstance { module.nixkube.hostStore.enable = enable; }).config;
        off = (render false).kubernetes.resources.nixkube.DaemonSet;
        onCfg = render true;
        on = onCfg.kubernetes.resources.nixkube.DaemonSet;
        hostMountPath = onCfg.nixkube.hostMountPath;
        pod = ds: ds.spec.template;
        matches =
          selector: labels: lib.all (k: labels.${k} or null == selector.${k}) (lib.attrNames selector);
        initNames = ds: map (c: c.name) (pod ds).spec.initContainers;
        firstInit = ds: lib.head (pod ds).spec.initContainers;
        node = ds: lib.head (lib.filter (c: c.name == "nix-node") (pod ds).spec.containers);
        envOf = ds: lib.listToAttrs (map (e: lib.nameValuePair e.name (e.value or null)) (node ds).env);
        hostPaths = ds: map (v: v.hostPath.path) (lib.filter (v: v ? hostPath) (pod ds).spec.volumes);
        volume = ds: name: (lib.head (lib.filter (v: v.name == name) (pod ds).spec.volumes)).hostPath.path;
        term =
          ds:
          let
            terms =
              (pod ds)
              .spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms;
          in
          (lib.head terms).matchExpressions;
        separate = on.nix-node-separate;
        host = on.nix-node-host;
      in
      assert lib.attrNames off == [ "nix-node" ];
      assert !(lib.elem "host-check" (initNames off.nix-node));
      assert !((pod off.nix-node).spec ? affinity);
      assert
        lib.attrNames on == [
          "nix-node-host"
          "nix-node-separate"
        ];
      # Each selects its own pods and not the other's.
      assert matches separate.spec.selector.matchLabels (pod separate).metadata.labels;
      assert matches host.spec.selector.matchLabels (pod host).metadata.labels;
      assert !(matches separate.spec.selector.matchLabels (pod host).metadata.labels);
      assert !(matches host.spec.selector.matchLabels (pod separate).metadata.labels);
      # Both still carry what the PodMonitor and the tests select on.
      assert (pod host).metadata.labels."app.kubernetes.io/component" == "node";
      assert
        term separate == [
          {
            key = "nixkube/host";
            operator = "NotIn";
            values = [ "nixos" ];
          }
        ];
      assert
        term host == [
          {
            key = "nixkube/host";
            operator = "In";
            values = [ "nixos" ];
          }
        ];
      assert
        (firstInit separate).command == [
          "nixkube-host-check"
          "--mode"
          "separate"
        ];
      assert
        (firstInit host).command == [
          "nixkube-host-check"
          "--mode"
          "host"
        ];
      assert
        initNames host == [
          "host-check"
          "appstarter-init"
        ];
      assert (envOf host).HOST_STORE == "true";
      assert (envOf separate).HOST_STORE == "false";
      # nixkube's own daemon on the host's /nix, off the host's socket, in
      # the host's pid namespace. The separate store keeps the default.
      assert (envOf host).NIX_DAEMON_SOCKET_PATH == "/nix/var/nixkube/daemon-socket/socket";
      assert !((envOf separate) ? NIX_DAEMON_SOCKET_PATH);
      assert (pod host).spec.hostPID or false;
      assert !((pod separate).spec.hostPID or false);
      assert !((pod off.nix-node).spec.hostPID or false);
      assert volume host "nix-root" == "/nix";
      assert volume separate "nix-root" == "${hostMountPath}/nix";
      assert !(lib.any (lib.hasPrefix hostMountPath) (hostPaths host));
      pkgs.runCommand "host-store-splits-the-node-daemonset" { } "echo ok > $out";

    /*
      `nixkube.node.enable = false` takes the node half out of the render.

      The option was declared and never read, so the DaemonSet, its
      PodMonitor and the CSIDriver all rendered with it off. A render is the
      only thing that shows it: nothing errors, and the objects the node pods
      read -- the ConfigMaps, the Secrets, the Role -- still render, because
      the cache side of an instance reads them too.
    */
    nodeEnableTakesTheNodeObjectsOut =
      let
        render =
          node:
          (kubenixInstance {
            module = {
              nixkube.node.enable = node;
              # On, so the PodMonitor is in scope for the assertion below.
              # Off by default, because it asserts the operator's CRDs.
              nixkube.metrics.podMonitor = true;
            };
          }).config;
        on = render true;
        off = render false;
        nsOf = cfg: cfg.kubernetes.resources.nixkube;
        # `or { }` because a driver object is cluster-scoped and no other
        # module here writes one: with the node off the whole bucket is gone.
        driversOf = cfg: cfg.kubernetes.resources.none.CSIDriver or { };
      in
      assert lib.attrNames (nsOf on).DaemonSet == [ "nix-node" ];
      # By name, because `PodMonitor` itself stays: `pynixd.nix` emits one for
      # the controller and the builders, and those are not node pods.
      assert (nsOf on).PodMonitor ? "nixkube";
      assert lib.attrNames (driversOf on) == [ "nixkube" ];
      assert !((nsOf off) ? DaemonSet);
      assert !(((nsOf off).PodMonitor or { }) ? "nixkube");
      assert !((driversOf off) ? "nixkube");
      pkgs.runCommand "node-enable-takes-the-node-objects-out" { } "echo ok > $out";

    # A NixKubeBundle's `config` gives an OCI image config per system, with its
    # placeholders replaced, and the pod fields with them kept for NRI
    # (nixidae/nixidae#1883). Strings stand in for store paths: nothing builds.
    bundleConfigShape =
      let
        x86 = "/nix/store/00000000000000000000000000000000-hello";
        arm = "/nix/store/11111111111111111111111111111111-hello";
        bundle = import ./nix/bundle.nix { inherit lib; };
        b = bundle {
          name = "shape";
          namespace = "apps";
          systems = {
            x86_64-linux = {
              result = x86;
              HELLO = "${x86}/bin/hello";
              HELLO_2 = "${x86}/bin/other";
            };
            aarch64-linux = {
              result = arm;
              HELLO = "${arm}/bin/hello";
              HELLO_2 = "${arm}/bin/other";
            };
          };
          config = {
            entrypoint = [ (b.placeholder "HELLO_2") ];
            cmd = [ "--greeting=${b.placeholder "HELLO"}" ];
            env.GREETER = b.placeholder "HELLO";
            user = {
              uid = 1000;
              gid = 100;
            };
            workingDir = "/home/app";
          };
        };
        arm' = b.ociConfig "aarch64-linux";
      in
      # The longer key is replaced whole, not as HELLO followed by "_2".
      assert arm'.Entrypoint == [ "${arm}/bin/other" ];
      assert arm'.Cmd == [ "--greeting=${arm}/bin/hello" ];
      assert
        arm'.Env == [
          "GREETER=${arm}/bin/hello"
          "PATH=/nix/var/result/bin"
        ];
      assert arm'.User == "1000:100";
      assert arm'.WorkingDir == "/home/app";
      assert (b.ociConfig "x86_64-linux").Entrypoint == [ "${x86}/bin/other" ];
      assert b.container.command == [ "nixkube.nixidae.org/HELLO_2" ];
      assert
        b.container.env == [
          {
            name = "GREETER";
            value = "nixkube.nixidae.org/HELLO";
          }
        ];
      assert
        b.container.securityContext == {
          runAsUser = 1000;
          runAsGroup = 100;
        };
      assert b.resource.spec.config.user.uid == 1000;
      pkgs.runCommand "bundle-config-shape" { } "echo ok > $out";

    assertionsNullShape =
      let
        instance = kubenixInstance {
          module.imports = [
            (
              { lib, ... }:
              {
                kubernetes.resources.nixkube.Deployment.nullprobe = {
                  # Labelled as ours, so this exercises the assertion rather
                  # than the warning for a neighbour's object.
                  metadata.labels."app.kubernetes.io/part-of" = "nixkube";
                  spec.template.spec.containers = lib.mkNamedList {
                    backend = {
                      image = "example/backend";
                      # Present and null, which is the shape that broke the
                      # assertion. Leaving it out gives a *missing* attribute
                      # instead, and `x or [ ]` handles that one -- so a probe
                      # that omits it passes whether the code is fixed or not.
                      #
                      # This attribute made exactly that mistake, and the test
                      # that convinced me otherwise was `c.volumeMounts or null
                      # == null`, which answers null for a missing attribute too.
                      volumeMounts = null;
                    };
                  };
                };
              }
            )
          ];
        };
        # Evaluate the probe, and do not build the manifest.
        #
        # `test -s ${"$"}{instance.manifestYAMLFile}` realises the whole closure,
        # and failed the check job on a runner with a cold store, for a test
        # whose entire subject is an evaluation. Forcing the one rendered
        # object runs the object check on it, and nothing is built.
        rendered = renderedObject instance "nullprobe";
      in
      builtins.deepSeq rendered (pkgs.runCommand "assertions-null-shape" { } "echo ok > $out");

    # Our own object with an empty env var is refused. The neighbour test
    # below proves the opposite half; this one proves the check fires at all.
    assertionsOwnRefused =
      let
        instance = kubenixInstance {
          module.imports = [
            (
              { lib, ... }:
              {
                kubernetes.resources.nixkube.Deployment.ours = {
                  metadata.labels."app.kubernetes.io/part-of" = "nixkube";
                  spec.template.spec.containers = lib.mkNamedList {
                    backend = {
                      image = "example/backend";
                      env = lib.mkNamedList {
                        EMPTY.value = "";
                      };
                    };
                  };
                };
              }
            )
          ];
        };
      in
      assert !(builtins.tryEval (builtins.deepSeq (renderedObject instance "ours") true)).success;
      pkgs.runCommand "assertions-own-refused" { } "echo ok > $out";

    # A neighbour's object is reported and not refused.
    #
    # config.kubernetes.resources holds every object of the whole instance, not
    # nixkube's, so an assertion that walks the lot lets a nixkube module veto a
    # consumer's unrelated chart. That happened: the empty-string check refused
    # to render a 448-object tree over two env vars in Rook's ceph-csi
    # controller, where `WATCH_NAMESPACE: ""` is the ordinary idiom for "all
    # namespaces". Nothing of nixkube's was wrong.
    #
    # This renders exactly that shape -- an empty env var on an object without
    # nixkube's part-of label -- and must evaluate. The warning still names it.
    assertionsNeighbourScope =
      let
        instance = kubenixInstance {
          module.imports = [
            (
              { lib, ... }:
              {
                kubernetes.resources.nixkube.Deployment.neighbour = {
                  spec.template.spec.containers = lib.mkNamedList {
                    manager = {
                      image = "example/rook";
                      env = lib.mkNamedList {
                        WATCH_NAMESPACE.value = "";
                      };
                    };
                  };
                };
              }
            )
          ];
        };
      in
      builtins.deepSeq (renderedObject instance "neighbour") (
        pkgs.runCommand "assertions-neighbour-scope" { } "echo ok > $out"
      );

    # An operator can cap or disable builders through nixkube.pynixd.settings.
    #
    # Both the built-in defaults and the shared settings were wrapped in
    # mkDefault, so two definitions of builder-max met at the same priority and
    # the evaluation failed with a conflict rather than one winning. mkForce did
    # not help, because mapAttrsRecursive re-wrapped it. The option that looks
    # like the way to cap builders could not set the three keys that have
    # defaults, which is every key anyone would want to change.
    builderSettingsOverride =
      let
        capped = kubenixInstance {
          module.config.nixkube.pynixd.settings = {
            builder-min = 0;
            builder-max = 0;
            builder-startup-timeout = 120;
            builder-backoff-cap = 60;
            builder-max-age = 0;
          };
        };
        stock = kubenixInstance { };
        got = capped.config.nixkube.pynixd.controller.settings;
        base = stock.config.nixkube.pynixd.controller.settings;

        # The value the program actually reads.
        #
        # Asserting the option alone is not enough, and this check made that
        # mistake first: the option merged correctly while the StatefulSet still
        # carried a hardcoded PYNIXD_BUILDER_MAX of "3". NixkubeCentralSettings
        # reads these from the environment only, so the literal won and capping
        # builders did nothing.
        envOf =
          instance: name:
          let
            pod = instance.config.kubernetes.resources.nixkube.StatefulSet.pynixd.spec.template.spec;
            container = lib.head (lib.filter (c: c.name == "pynixd") pod.containers);
          in
          (lib.head (lib.filter (e: e.name == name) container.env)).value;
      in
      assert got.builder-min == 0 && got.builder-max == 0;
      # The defaults still apply where the operator said nothing.
      assert got.idle-timeout == 300;
      assert base.builder-min == 1 && base.builder-max == 3;
      assert envOf capped "PYNIXD_BUILDER_MAX" == "0";
      assert envOf capped "PYNIXD_BUILDER_MIN" == "0";
      assert envOf stock "PYNIXD_BUILDER_MAX" == "3";
      assert envOf stock "PYNIXD_BUILDER_MIN" == "1";
      # The startup watchdog and the failure backoff read the environment the
      # same way, so they need the same assertion.
      assert envOf capped "PYNIXD_BUILDER_STARTUP_TIMEOUT" == "120";
      assert envOf capped "PYNIXD_BUILDER_BACKOFF_CAP" == "60";
      assert envOf stock "PYNIXD_BUILDER_STARTUP_TIMEOUT" == "600";
      assert envOf stock "PYNIXD_BUILDER_BACKOFF_CAP" == "600";
      # Under the 12 hours at which KubeJobNotCompleted fires.
      assert envOf capped "PYNIXD_BUILDER_MAX_AGE" == "0";
      assert envOf stock "PYNIXD_BUILDER_MAX_AGE" == "21600";
      # activeDeadlineSeconds is deliberately absent from the builder Job. It
      # measures a Job's whole life, and a builder Job runs for hours, so any
      # value that bounds a Pod hung before startup kills working builders
      # mid-build. The bound is `builder-startup-timeout`, in the manager.
      assert
        !(builtins.hasAttr "activeDeadlineSeconds" stock.config.kubernetes.resources.nixkube.PodTemplate.nixkube-builder.template.spec);
      pkgs.runCommand "builder-settings-override" { } "echo ok > $out";

    # A caller's `sources` decide which pynixd and dinix nixkube uses, through
    # the overlay and through the kubenix modules alike. Both read this
    # repository's own lock instead, so a caller that bumped its umbrella still
    # ran a pynixd 124 commits behind (#79).
    callerSourcesReachPynixd =
      let
        fixture = ./nix/fixtures/caller-pynixd;
        marked = sources // {
          pynixd = fixture;
          dinix = fixture;
        };
        viaOverlay = (import ./. { sources = marked; }).internal.pkgs.pynixd;
        viaModule =
          (kubenixInstance { module._module.args.sources = lib.mkForce marked; }).config.nixkube.dinix;
      in
      assert viaOverlay == "caller-pynixd";
      assert viaModule == fixture;
      pkgs.runCommand "caller-sources-reach-pynixd" { } "echo ok > $out";

    # Every source is a fetched tree, not a directory on somebody's disk.
    #
    # A source read as a directory is a different input from the tree CI
    # fetches, so the same commit builds different packages in the two places.
    # Nothing says so at the time: the build succeeds, and a node later asks its
    # substituters for a store path that was never built anywhere.
    #
    # Three separate places had this: working copies read as directories, an
    # overlay that resolved pynixd from a sibling directory or an unpinned
    # branch, and Python's caches in the package sources. All three produced
    # one symptom, and the first two are invisible to any check that only looks
    # at one checkout. nixidae's nix/wire.nix copies what git tracks of each
    # source to a store path, so a build here and in CI read one tree.
    sourcesAreLocked =
      let
        loose = lib.filterAttrs (_: value: !(lib.hasPrefix builtins.storeDir (toString value))) sources;
        names = lib.attrNames loose;
      in
      assert lib.assertMsg (names == [ ]) ''
        These sources are directories rather than fetched trees:

        ${lib.concatMapStringsSep "\n" (n: "  ${n} -> ${toString loose.${n}}") names}

        A build here and a build in CI disagree when that happens, and the
        difference shows up on a cluster rather than here: a node asks its
        substituters for a store path that was never built anywhere.
      '';
      pkgs.runCommand "sources-are-locked" { } "echo ok > $out";

    # nix-node reports whether its driver answers.
    #
    # The container had a livenessProbe and no readinessProbe. The liveness
    # path works -- restartCount climbed 3 -> 6 on nixlab2 while the driver was
    # dead -- but a container with no readinessProbe is Ready as soon as it
    # runs. So `kubectl get pods` said ready=true for six minutes of a node
    # that could not mount anything, and builders kept being sent to it.
    #
    # Asserted against the rendered container, not the option, and against the
    # sidecar that serves the port. A probe pointing at a port nothing serves
    # would pass an option-level check and fail on a cluster.
    #
    # Readiness is nixkube's own `/readyz` (`readiness.py`), liveness the
    # sidecar's `/healthz`. The sidecar answers 500 for a not-ready Probe on
    # its only endpoint, so a node that is behind (nixidae/nixidae#1220) would
    # restart if readiness and liveness shared it.
    nodeDriverReadiness =
      let
        instance = kubenixInstance { };
        podSpec = instance.config.kubernetes.resources.nixkube.DaemonSet.nix-node.spec.template.spec;
        containerNamed = name: lib.head (lib.filter (c: c.name == name) podSpec.containers);
        node = containerNamed "nix-node";
        sidecar = containerNamed "livenessprobe-nixkube";
        port = node.livenessProbe.httpGet.port;
        readinessPort = node.readinessProbe.httpGet.port;
        env = lib.listToAttrs (map (e: lib.nameValuePair e.name (e.value or null)) node.env);
        initEnv = lib.listToAttrs (
          map (e: lib.nameValuePair e.name (e.value or null))
            (lib.head (lib.filter (c: c.name == "appstarter-init") podSpec.initContainers)).env
        );
      in
      assert node.livenessProbe.httpGet.path == "/healthz";
      assert node.readinessProbe.httpGet.path == "/readyz";
      assert readinessPort != port;
      # Something has to answer on each port: the sidecar, and nixkube.
      assert lib.elem "--health-port=${toString port}" sidecar.args;
      assert env.READINESS_PORT == toString readinessPort;
      assert lib.any (p: p.containerPort == readinessPort) node.ports;
      # nixkube compares against what appstarter-init fetched.
      assert env.APPSTARTER_WANTED == initEnv.APPSTARTER_WANTED;
      # NotReady has to be reported before the restart, or it says nothing new.
      assert
        node.readinessProbe.failureThreshold * node.readinessProbe.periodSeconds
        < node.livenessProbe.failureThreshold * node.livenessProbe.periodSeconds;
      # A slow start must not count as a dead driver.
      assert node.startupProbe.httpGet == node.livenessProbe.httpGet;
      assert node.startupProbe.failureThreshold * node.startupProbe.periodSeconds >= 300;
      pkgs.runCommand "node-driver-readiness" { } "echo ok > $out";

    # A probe that a busy pynixd cannot answer kills the push it is busy with.
    #
    # The kubelet's own `timeoutSeconds` is 1. A pynixd ingesting a
    # multi-hundred-megabyte store transfer does not answer a dial inside a
    # second, so the liveness probe fails and the container is killed. Measured
    # twice on one cluster while pushing 186 MiB: `exitCode: 143`,
    # `restartCount: 2`. The push reports `Nix daemon disconnected
    # unexpectedly`, never a probe failure, so nothing points at the probe.
    # Issue nixidae/nixidae#432.
    #
    # Asserted on the rendered pod spec, because the defect was a field nobody
    # wrote: an option-level check would have passed while the kubelet applied
    # its own default.
    pynixdProbesSurviveAPush =
      let
        instance = kubenixInstance { };
        res = instance.config.kubernetes.resources.nixkube;
        # A StatefulSet keeps its pod spec under `spec.template.spec`, a
        # PodTemplate under `template.spec`.
        containerNamed = podSpec: name: lib.head (lib.filter (c: c.name == name) podSpec.containers);
        subjects = {
          controller = containerNamed res.StatefulSet.pynixd.spec.template.spec "pynixd";
          builder = containerNamed res.PodTemplate.nixkube-builder.template.spec "pynixd";
        };
        # Every probe asks the event loop a question, over the port that
        # answers it. A `tcpSocket` probe is completed by the kernel from the
        # listen backlog, so it passes against a pynixd that has stopped serving
        # -- issue #53. The port is named rather than numbered because the
        # container, the probes and the scrape discovery all have to agree, and
        # a name is the one spelling that cannot drift.
        asks =
          p:
          assert p ? httpGet;
          assert p.httpGet.path == "/healthz";
          assert p.httpGet.port == "http";
          true;
        ok =
          c:
          assert lib.all asks [
            c.livenessProbe
            c.readinessProbe
            c.startupProbe
          ];
          # The whole of the defect: absent means 1.
          assert c.livenessProbe.timeoutSeconds > 1;
          assert c.readinessProbe.timeoutSeconds > 1;
          # One slow answer must not kill it either.
          assert c.livenessProbe.failureThreshold > 1;
          # A cold pynixd restoring its store gets longer than a running one.
          assert
            c.startupProbe.failureThreshold * c.startupProbe.periodSeconds
            > c.livenessProbe.failureThreshold * c.livenessProbe.periodSeconds;
          true;
      in
      assert lib.all ok (lib.attrValues subjects);
      pkgs.runCommand "pynixd-probes-survive-a-push" { } "echo ok > $out";

    # Does any private key reach the Nix store?
    #
    # /nix/store is world readable, and a manifest rendered here is a store
    # path. So a private key that reaches this render is readable by every user
    # on every machine that builds or substitutes it, and it stays readable --
    # a store path is immutable and lives until it is garbage collected.
    #
    # nixkube never generates a keypair at evaluation time. The Job of
    # `kubenix/secret.nix` makes them in the cluster, at deploy time. What this
    # repository renders is the Job, the secret's name, and a mount path. `keys/*.pub` are public halves and are
    # filtered by suffix.
    #
    # That is an invariant, not an observation, so it is checked rather than
    # documented. Adding a `Secret` with `data` to the module would be an
    # ordinary-looking change and this is what says no.
    noPrivateKeysInManifest =
      pkgs.runCommand "no-private-keys-in-manifest" { nativeBuildInputs = [ pkgs.jq ]; }
        ''
          manifest=${kubenixApply.manifestJSONFile}

          # A rendered Secret carrying material. `nixkube/discard` does not help
          # here: the key would be in the JSON itself, not in a store path it
          # names.
          carriers=$(jq -r '
            [ (.items // [.])[]
              | select(.kind == "Secret")
              | select((.data // .stringData) != null)
              | .metadata.name ] | join(", ")
          ' "$manifest")
          if [ -n "$carriers" ]; then
            echo "Secret objects rendered with inline material: $carriers" >&2
            echo "Generate them in the cluster instead. See kubenix/secret.nix." >&2
            exit 1
          fi

          # And the shape a key takes when it arrives some other way -- read from
          # a path with builtins.readFile, or pasted into an option.
          if grep -qE 'PRIVATE KEY|BEGIN OPENSSH' "$manifest"; then
            echo "The rendered manifest contains private key material." >&2
            echo "/nix/store is world readable, so this publishes it." >&2
            exit 1
          fi

          touch $out
        '';

    # Can the builder manager watch what it decides on?
    #
    # It watches CSINode to find nodes where the nixkube CSI driver is
    # registered, and patches the Node with the result. A missing grant does
    # not crash it: `_watch_nodes` catches, logs `node_watch_error` and sleeps
    # ten seconds, for ever. So the cluster looks healthy, no node is ever
    # probed, and the only evidence is one line in a log nobody reads.
    #
    # Against the rendered manifest, because the ClusterRole is what the
    # apiserver reads.
    probeWatchHasRbac = pkgs.runCommand "probe-watch-has-rbac" { nativeBuildInputs = [ pkgs.jq ]; } ''
      # `$rules` is bound before the map, because inside `map` the input is
      # the triple being tested and not the document.
      missing=$(jq -r '
        [ (.items // [.])[] | select(.kind == "ClusterRole" and .metadata.name == "nixkube") | .rules[] ] as $rules
        | def granted($group; $resource; $verb):
            [ $rules[]
              | select(.apiGroups | index($group))
              | select(.resources | index($resource))
              | select((.verbs | index($verb)) or (.verbs | index("*")))
            ] | length > 0;

          [ ["storage.k8s.io", "csinodes", "watch"],
            ["storage.k8s.io", "csinodes", "list"],
            ["", "nodes", "get"],
            ["", "nodes", "patch"]
          ]
          | map(select(granted(.[0]; .[1]; .[2]) | not) | join(" "))
          | join("; ")
      ' ${kubenixApply.manifestJSONFile})

      if [ -n "$missing" ]; then
        echo "The ClusterRole does not grant: $missing" >&2
        echo "Node probing fails silently without these. See kubenix/rbac.nix." >&2
        exit 1
      fi
      touch $out
    '';

    # Does a builder present the host key the controller pins?
    #
    # `ssh_known_hosts` names one ed25519 key for `*`, and asyncssh derives the
    # acceptable server-host-key algorithms from that entry. A builder with no
    # `PYNIXD_SSH_HOST_KEY` generates a fresh ssh-rsa key instead, the
    # intersection is empty, and the exchange dies before authentication:
    #
    #   asyncssh.misc.KeyExchangeFailed: Unable to find compatible server host key
    #
    # Measured on nixlab2: 82 builders registered, 82 ssh_connect_failed, none
    # ever reachable. The builders were healthy. Nothing else reports this --
    # the Job runs, the pod is Ready, and only the controller's own traceback
    # says why -- so it is asserted here.
    #
    # Against the rendered template and the rendered StatefulSet, and against
    # the volume rather than the string. A path that matches no mount would
    # pass a string comparison and fail on a cluster.
    builderPresentsPinnedHostKey =
      let
        res = kubenixApply.config.kubernetes.resources.nixkube;
        hostKeyOf =
          spec:
          let
            container = lib.head (lib.filter (c: c.name == "pynixd") spec.containers);
            env = lib.filter (e: e.name == "PYNIXD_SSH_HOST_KEY") (container.env or [ ]);
          in
          assert lib.assertMsg (env != [ ]) "pynixd container has no PYNIXD_SSH_HOST_KEY";
          rec {
            path = (lib.head env).value;
            # `mountPath + "/"`, because these are path prefixes and not string
            # prefixes. The controller mounts ssh-config at /etc/ssh, which is a
            # string prefix of /etc/ssh-key/id_ed25519 and not a path one, and
            # sorts first -- so a plain hasPrefix picks the ConfigMap and asks
            # it for a secretName it does not have.
            matches = lib.filter (m: lib.hasPrefix (m.mountPath + "/") path) (container.volumeMounts or [ ]);
            mount =
              assert lib.assertMsg (
                lib.length matches == 1
              ) "PYNIXD_SSH_HOST_KEY ${path} is under ${toString (lib.length matches)} mounts";
              lib.head matches;
            secret = (lib.head (lib.filter (v: v.name == mount.name) spec.volumes)).secret.secretName;
          };
        builder = hostKeyOf res.PodTemplate.nixkube-builder.template.spec;
        controller = hostKeyOf res.StatefulSet.pynixd.spec.template.spec;
      in
      # Both sides of the connection have to name one keypair, or the pin the
      # controller carries cannot match what the builder offers.
      assert builder.secret == controller.secret;
      # ed25519, because the known_hosts entry is. A key of another type is the
      # defect this check exists for.
      assert lib.hasInfix "ed25519" builder.path;
      pkgs.runCommand "builder-presents-pinned-host-key" { } "echo ok > $out";

    # The switch Job sees its store read-only. As root on python3Minimal it
    # otherwise writes __pycache__ into a store path, and the copy of its
    # closure to a host that lacks that path fails its NAR hash. Measured on
    # sg1's gx10-1759, 2026-11-02: the same Job failed without this mount
    # and completed with it. Issue #1124.
    switchStoreIsReadOnly =
      let
        spec =
          (kubenixInstance {
            module.nixkube.nixosHost.enable = true;
          }).config.kubernetes.resources.nixkube.PodTemplate.nixkube-nixos-host.template.spec;
        container = lib.head spec.containers;
        at = path: lib.filter (m: m.mountPath == path) container.volumeMounts;
        root = at "/nix";
        store = at "/nix/store";
      in
      assert lib.assertMsg (
        lib.length store == 1
      ) "the switch container mounts /nix/store ${toString (lib.length store)} times";
      assert lib.assertMsg ((lib.head store).readOnly or false
      ) "the switch container's /nix/store is writable";
      assert lib.assertMsg (
        lib.length root == 1 && (lib.head root).name == (lib.head store).name
      ) "/nix/store is not the same volume as /nix";
      pkgs.runCommand "switch-store-is-read-only" { } "echo ok > $out";

    /**
      A CSI volume as a composefs image, built with this pkgs' tools.
      `nix/composefs.nix` says what it holds and why it takes its tools as
      arguments.
    */
    composefsImage =
      {
        roots,
        primary ? null,
        opaque ? true,
      }:
      import ./nix/composefs.nix {
        inherit roots primary opaque;
        tools = { inherit (pkgs) nixkube composefs nix; };
        inherit (pkgs.stdenv.hostPlatform) system;
      };

    # The image for hello holds hello's whole closure as references, so a GC
    # root on an image keeps what it presents; and it carries its database.
    composefsImageHoldsItsClosure =
      let
        # Not the form nodes share: that one names its inputs as bare store
        # paths, and builds only where they exist already.
        image = composefsImage {
          roots = [ pkgs.hello ];
          primary = pkgs.hello;
          opaque = false;
        };
        held = pkgs.closureInfo { rootPaths = [ image ]; };
        wanted = pkgs.closureInfo { rootPaths = [ pkgs.hello ]; };
      in
      pkgs.runCommand "composefs-image-holds-its-closure" { } ''
        test -s ${image}/image.cfs
        test -s ${image}/db/db.sqlite
        while read -r path; do
          grep -qx "$path" ${held}/store-paths || { echo "the image does not hold $path"; exit 1; }
        done < ${wanted}/store-paths
        ${pkgs.composefs}/bin/composefs-info ls ${image}/image.cfs > listing
        grep -q '^/bin/hello' listing || { echo "no /bin/hello at the root"; head listing; exit 1; }
        grep -q '^/nix/var/nix/db/db.sqlite' listing || { echo "no database"; exit 1; }
        echo ok > $out
      '';

    # The nixkube wrapper names the tools `composefsImage` passes. A node
    # writes the image's derivation from these, and any other path is another
    # derivation: the node would never find CI's image.
    nixkubeNamesComposefsTools =
      let
        wrapper = "${pkgs.nixkube}/bin/nixkube";
      in
      pkgs.runCommand "nixkube-names-composefs-tools" { } ''
        grep -q "NIXKUBE_PACKAGE='\?${pkgs.nixkube}'\?" ${wrapper} || { echo "NIXKUBE_PACKAGE"; exit 1; }
        grep -q "NIXKUBE_COMPOSEFS='\?${pkgs.composefs}'\?" ${wrapper} || { echo "NIXKUBE_COMPOSEFS"; exit 1; }
        grep -q "NIXKUBE_NIX='\?${pkgs.nix}'\?" ${wrapper} || { echo "NIXKUBE_NIX"; exit 1; }
        echo ok > $out
      '';

    # NixOS modules for the hosts nixkube runs on. `host` is the boot
    # assessment a NixOSRollout that reboots wants.
    nixosModules.host = ./nix/host.nix;

    # Tests written as nixos-test modules, run as vivarium guests: a
    # sandboxed build, a `.driver` run and an MCP session are the same test.
    nixosTests =
      let
        inherit ((import sources.vivarium { inherit pkgs sources; }).lib) fromNixosTest;
      in
      {
        # Whether `nix build` works inside a store made of bind mounts. Issue
        # #65 rests on the answer, and nothing short of real root can ask it.
        bind-farm = fromNixosTest (import ./tests/nixos/bind-farm.nix { inherit pkgs lib; });

        # A mount flag can only be checked by mounting. Issue #66.
        csi-mount-rec = fromNixosTest (import ./tests/nixos/csi-mount-rec.nix { inherit pkgs lib; });

        # A CSI volume that asks for a farm: published, read-only, torn down.
        # nixidae/nixidae#1560.
        csi-farm = fromNixosTest (import ./tests/nixos/csi-farm.nix { inherit pkgs lib; });

        # A burst of unpublishes over many farm volumes leaves the event loop
        # free. nixidae/nixidae#1829.
        csi-burst = fromNixosTest (import ./tests/nixos/csi-burst.nix { inherit pkgs lib; });
        # Farm bind churn in the root mount namespace against a private one: what
        # it costs systemd. nixidae/nixidae#1832.
        mount-churn = fromNixosTest (import ./tests/nixos/mount-churn.nix { inherit pkgs lib; });

        # A writable farm on the pod's emptyDir: no bind at the emptyDir's own
        # path, outputs on the pod's disk. nixidae/nixidae#1560.
        csi-farm-disk = fromNixosTest (import ./tests/nixos/csi-farm-disk.nix { inherit pkgs lib; });

        # A container's own /nix/store at a second path, through NRI's mount
        # worker: `PATH=/nix/store`.
        nri-store-mount = fromNixosTest (import ./tests/nixos/nri-store-mount.nix { inherit pkgs lib; });

        # nixkube's own `build_farm`, as root against a real closure. Issue #65.
        farm-builder = fromNixosTest (import ./tests/nixos/farm-builder.nix { inherit pkgs lib; });

        # Whether composefs can present a CSI volume: one mount, real files,
        # nothing linked out of the store. A measurement. Issues #68 and #25.
        composefs = fromNixosTest (import ./tests/nixos/composefs.nix { inherit pkgs lib; });

        # A CSI volume as one composefs mount, through nixkube's own code, with
        # the node building CI's derivation. Issues #68 and #25.
        csi-composefs = fromNixosTest (
          import ./tests/nixos/csi-composefs.nix { inherit pkgs lib composefsImage; }
        );
      };

    treefmt = (import sources.treefmt-nix).mkWrapper pkgs {
      projectRootFile = "default.nix";
      programs.fish_indent.enable = true;
      programs.nixfmt.enable = true;
      programs.ruff-check.enable = true;
      programs.ruff-format.enable = true;
      programs.shellcheck.enable = true;
      programs.yamlfmt.enable = true;
    };

    # `graphviz` by name, or python3Packages' library of that name arrives
    # and Sphinx finds no `dot`.
    inherit ((import sources.nixvenv { inherit pkgs; }).lib) nixvenv;
    nixkube-docs = pkgs.python3Packages.callPackage ./nix/docs.nix {
      inherit (pkgs) graphviz;
      inherit nixvenv optionsJson;
    };

    nixImage = pkgs.callPackage ./niximage.nix {
      inherit sources;
      inherit (sources) dinix;
    };
    scratchImage = pkgs.callPackage ./scratchimage.nix { };

    # Two spikes on how the image is layered. Nothing in CI reads these, and
    # `niximage.nix` is untouched. nixkube issue #47.
    spike = {
      n2c = import ./nix/image-spike/nix2container.nix { inherit pkgs sources; };
      dockertools = import ./nix/image-spike/dockertools.nix { inherit pkgs; };
    };

    # Every image the node DaemonSet names, as a tarball a UML guest can import.
    # There is no registry in a Nix build sandbox. See nix/uml/images.nix.
    umlImages = pkgs.callPackage ./nix/uml/images.nix { inherit nixImage scratchImage; };

    # Do those tarballs carry the tags the DaemonSet asks for? Seconds, against
    # twenty minutes of cluster before an ErrImagePull says the same thing.
    umlImagesMatch = umlImages.check umlManifest.manifestJSONFile;

    # nixkube on a real node, under User-Mode Linux, in a Nix build sandbox --
    # so no KVM, no root, and a derivation that passes or fails. See nix/uml.
    umlManifest = kubenixInstance {
      module.imports = [
        ./kubenix/ci
        ./nix/uml/manifest.nix
        ./nix/uml/workloads.nix
      ];
    };

    umlTest = pkgs.callPackage ./nix/uml {
      inherit sources umlImages;
      manifest = umlManifest;
    };

    /*
      `umlTest` on every combination the README's runtime table claims, one
      attribute each, by hand. CI runs only `uml-containerd-hoststore`, on
      QEMU and with some of its phases (ci/workflows/tests.nix):

          nix run --file . internal.umlMatrix.krun-crio.driver -- --out ./o
          nix build --file . internal.umlMatrix.qemu-crio-kata

      A cell fixes backend, CRI and Kata, so no environment variable can
      change what it runs. The `-kata` cells need nested virtualization.
    */
    umlMatrix =
      let
        cell =
          backend: cri: kata:
          let
            name = "${backend}-${cri}${lib.optionalString kata "-kata"}";
          in
          lib.nameValuePair name (
            pkgs.callPackage ./nix/uml {
              inherit sources umlImages;
              manifest = umlManifest;
              matrixCell = { inherit backend cri kata; };
              attrPath = [
                "internal"
                "umlMatrix"
                name
              ];
            }
          );
      in
      lib.listToAttrs [
        # krun first: the fastest backend. UML is the mode for a host with
        # no /dev/kvm, and its one CPU leaves cp no room to schedule
        # (nixidae/nixidae#1879).
        (cell "krun" "containerd" false)
        (cell "krun" "crio" false)
        (cell "qemu" "containerd" false)
        (cell "qemu" "crio" false)
        (cell "uml" "containerd" false)
        (cell "uml" "crio" false)
        (cell "qemu" "containerd" true)
        (cell "qemu" "crio" true)
      ]
      // lib.genAttrs' [ "containerd" "crio" ] (
        # The node runs from the guest's own /nix, as on a NixOS host, with
        # the separate store before it to retire. Issue #25.
        cri:
        lib.nameValuePair "uml-${cri}-hoststore" (
          pkgs.callPackage ./nix/uml {
            inherit sources umlImages;
            manifest = kubenixInstance {
              module.imports = [
                ./kubenix/ci
                ./nix/uml/manifest.nix
                ./nix/uml/workloads.nix
                { nixkube.hostStore.enable = true; }
              ];
            };
            matrixCell = {
              backend = "uml";
              inherit cri;
              kata = false;
            };
            attrPath = [
              "internal"
              "umlMatrix"
              "uml-${cri}-hoststore"
            ];
          }
        )
      )
      // {
        # A kernel without EROFS, as on Talos and GKE's COS: the node's own
        # probe sends CSI to hardlink trees and NRI to the bind farm.
        qemu-containerd-noerofs = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = umlManifest;
          matrixCell = {
            backend = "qemu";
            cri = "containerd";
            kata = false;
            erofs = false;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "qemu-containerd-noerofs"
          ];
        };

        # Central runs no Nix daemon and builds nothing itself, as sg1's
        # does: every build reaches a build pod.
        #
        #     NIXKUBE_UML_PHASES=cluster,deploy,workloads,buildpods \
        #       nix run --file . internal.umlMatrix.qemu-containerd-daemonless.driver -- --out ./o
        qemu-containerd-daemonless = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = kubenixInstance {
            module.imports = [
              ./kubenix/ci
              ./nix/uml/manifest.nix
              ./nix/uml/workloads.nix
              {
                nixkube.pynixd.controller.settings.stores.local = {
                  type = "local-socket";
                  no_schedule = true;
                };
              }
            ];
          };
          matrixCell = {
            backend = "qemu";
            cri = "containerd";
            kata = false;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "qemu-containerd-daemonless"
          ];
        };

        # One builder that stays on every node, and build pods for what does not fit it. nixidae/nixidae#1544.
        #
        #     NIXKUBE_UML_PHASES=cluster,deploy,nodebuilders,nodedrain \
        #       nix run --file . internal.umlMatrix.qemu-containerd-nodebuilders.driver -- --out ./o
        qemu-containerd-nodebuilders = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = kubenixInstance {
            module.imports = [
              ./kubenix/ci
              ./nix/uml/manifest.nix
              ./nix/uml/node-builders.nix
            ];
          };
          matrixCell = {
            backend = "qemu";
            cri = "containerd";
            kata = false;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "qemu-containerd-nodebuilders"
          ];
        };

        # Node builders on the store of their host, privileged. `cp` has KVM and `worker` has none. The host needs
        # nested virtualization, so by hand only. nixidae/nixidae#2310.
        #
        #     NIXKUBE_UML_PHASES=cluster,deploy,hostbuilders \
        #       nix run --file . internal.umlMatrix.qemu-containerd-hostbuilders.driver -- --out ./o
        qemu-containerd-hostbuilders = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = kubenixInstance {
            module.imports = [
              ./kubenix/ci
              ./nix/uml/manifest.nix
              ./nix/uml/host-builders.nix
            ];
          };
          matrixCell = {
            backend = "qemu";
            cri = "containerd";
            kata = false;
            nested = true;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "qemu-containerd-hostbuilders"
          ];
        };

        # What the builds of a node builder leave to a pod and to a service of the node, with the store on a volume of
        # its own. nixidae/nixidae#2208.
        #
        #     NIXKUBE_UML_PHASES=cluster,deploy,besteffort \
        #       nix run --file . internal.umlMatrix.qemu-containerd-besteffort.driver -- --out ./o
        qemu-containerd-besteffort = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = kubenixInstance {
            module.imports = [
              ./kubenix/ci
              ./nix/uml/manifest.nix
              ./nix/uml/node-builders.nix
              ./nix/uml/best-effort.nix
            ];
          };
          matrixCell = {
            backend = "qemu";
            cri = "containerd";
            kata = false;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "qemu-containerd-besteffort"
          ];
        };

        # CSI volumes as hardlink trees, which every node whose kernel fails
        # the composefs probe still uses. Issue #68.
        uml-containerd-hardlinks = pkgs.callPackage ./nix/uml {
          inherit sources umlImages;
          manifest = kubenixInstance {
            module.imports = [
              ./kubenix/ci
              ./nix/uml/manifest.nix
              ./nix/uml/workloads.nix
              { nixkube.csi.composefs = false; }
            ];
          };
          matrixCell = {
            backend = "uml";
            cri = "containerd";
            kata = false;
          };
          attrPath = [
            "internal"
            "umlMatrix"
            "uml-containerd-hardlinks"
          ];
        };
      };

    /*
      The kind jobs, on a guest instead of on a container.

      `umlTest` breaks a node nine ways to see whether the driver comes back.
      This one asks what the kind jobs ask: that `kubenixDeploy` works, that
      the DaemonSet rolls out, that the test workloads complete, and that
      deleting them cleans up -- on a node that pulls its own images and has
      had nothing done to it.

      Not a check and not in CI's sandbox: the node pulls from
      registry.k8s.io and what it deploys comes from ghcr.io.

      Two of them, for the two kind jobs: `test-kind-nocache` deploys
      kubenixCI2 and `test-kind-cache` deploys kubenixCI1, which brings the
      pynixd cache with it.  Everything else is the same, down to the job
      lists -- ./ci/test-jobs.nix.

          nix run --file . internal.ciTest.driver -- --out ./o        # no pynixd, kubenixCI2
          nix run --file . internal.ciTestCache.driver -- --out ./o   # pynixd, kubenixCI1

      A guest takes 14 GB, so these are two runs and not one.
    */
    # What the test workloads are, and what each one is supposed to do.
    testJobs = import ./ci/test-jobs.nix;

    ciTest = pkgs.callPackage ./nix/uml/ci.nix {
      inherit sources umlImages;
      name = "nixkube-ci";
      instance = kubenixCIGuest ciModules.two;
      workloads = kubenixCITest;
      deployedJobs = testJobs.deployed;
      assertedJobs = testJobs.asserted;
      rejectedJobs = testJobs.rejected;
      lan = {
        network = "nixkube-ci";
        address = "10.105.0.1/24";
      };
    };

    ciTestCache = pkgs.callPackage ./nix/uml/ci.nix {
      inherit sources umlImages;
      name = "nixkube-ci-cache";
      instance = kubenixCIGuest ciModules.one;
      workloads = kubenixCITest;
      deployedJobs = testJobs.deployed;
      assertedJobs = testJobs.asserted;
      rejectedJobs = testJobs.rejected;
      lan = {
        network = "nixkube-ci-cache";
        address = "10.106.0.1/24";
      };
    };
    /*
      `ciTest` and `ciTestCache` on CRI-O, by hand and never in CI: the same
      deployment and jobs on the other CRI.

          nix run --file . internal.ciMatrix.crio.driver -- --out ./o
    */
    ciMatrix =
      let
        # Only a build pod offers this feature, so the provisioned builder cannot take the test's build.
        centralBuildPods = {
          builds = true;
          systemFeatures = [ "nixkube-build-pod" ];
          mandatoryFeatures = [ "nixkube-build-pod" ];
        };
        centralBucket = {
          buildPods = centralBuildPods;
          pynixd.trustClusterKey = true;
          pynixd.controller.settings.stores.local = {
            type = "local-socket";
            store_path = "/data/central";
            managed = true;
            no_schedule = true;
            bucket = {
              type = "local-binary-cache";
              path = "/data/bucket";
              secret_key = "/etc/nix-key/nix_ed25519";
            };
            # The pod's own store: the old central's paths, taken in when a read names one.
            seed = "local?root=/data";
          };
        };
        centralHA = {
          buildPods = centralBuildPods;
          # A build that asks for no feature runs on a node's builder, which follows a takeover (#2198).
          nodeBuilders = {
            enable = true;
            memoryFloor = 1024;
            settings.log_level = "INFO";
          };
          pynixd.trustClusterKey = true;
          pynixd.replicas = 2;
          # Nothing pushes pynixd into the pods' shared bucket before the first boot, and a named substituter refuses
          # the image's `cacheEnv` (nixidae/nixidae#1930). With none, the init container boots from the image.
          pynixd.bootSubstituters = [ ];
          pynixd.extraVolumes.ha-bucket.hostPath = {
            path = "/var/lib/pynixd-bucket";
            type = "Directory";
          };
          pynixd.extraVolumeMounts.ha-bucket.mountPath = "/bucket";
          # The lease's events (`lease_taken`, `lease_released`) are INFO: what the test reads when a step is slow.
          pynixd.controller.settings.log_level = "INFO";
          pynixd.controller.settings.stores.local = {
            type = "local-socket";
            store_path = "/data/central";
            managed = true;
            no_schedule = true;
            bucket = {
              type = "local-binary-cache";
              path = "/bucket";
              secret_key = "/etc/nix-key/nix_ed25519";
            };
            postgres = {
              conninfo = "postgresql://pynixd@10.117.0.1/pynixd";
              lease = { };
            };
          };
        };
        onCrio =
          test:
          test.extend {
            modules = [
              {
                name = lib.mkForce "${test.config.name}-crio";
                nodes.cp.services.vivarium-k8s.cri = "crio";
              }
            ];
          };
      in
      {
        crio = onCrio ciTest;
        crio-cache = onCrio ciTestCache;
      }
      // lib.mapAttrs ciVariant {
        # `ciTest` with host store on: the NixOS guest runs nixkube from
        # its own /nix. Issue #25.
        hoststore = {
          subnet = 107;
          nixkube.hostStore.enable = true;
        };
        # And on a node that is not NixOS, which keeps the separate store.
        hoststore-foreign = {
          foreignHost = true;
          subnet = 108;
          nixkube.hostStore.enable = true;
        };
        # Central builds on build pods: a client builds through central over
        # `ssh-ng`, as `solid deploy` does on sg1. The cluster key is the client.
        # And on the builder Jobs beside them, as on sg1: only a Job offers
        # `nixkube-builder-job` (./nix/uml/ci.nix), so the planner builds go there.
        central-builds = {
          cache = true;
          subnet = 109;
          nixkube = {
            buildPods = centralBuildPods;
            pynixd.trustClusterKey = true;
            pynixd.builder.nixConfig.settings.system-features = [ "nixkube-builder-job" ];
          };
        };
        # And central a bucket store, as sg1 tried on 2026-12-14: its catalog
        # at /data/central, its NARs in a `file` bucket on the same claim, and
        # the pod's own store at /data its seed. `file`, not `s3`: no failure
        # sg1 hit depends on where the bucket is.
        central-bucket = {
          cache = true;
          subnet = 110;
          nixkube = centralBucket;
        };
        # sg1's move: a filesystem central takes a build, then a redeploy makes it the bucket central above, which
        # must still serve that build's output (from the old store, its seed) and build on a pod.
        central-migrate = {
          cache = true;
          subnet = 111;
          nixkube = {
            buildPods = centralBuildPods;
            pynixd.trustClusterKey = true;
          };
          migrateTo = centralBucket;
        };
        # Two central pods, one serving: the bucket and a PostgreSQL lease on the node. The holder points the
        # Services at itself (pynixd's docs/design/kubernetes-ha-routing.md). `./nix/uml/ci_ha.py`.
        central-ha = {
          cache = true;
          subnet = 117;
          nixkube = centralHA;
          script = ./nix/uml/ci_ha.py;
          nodeModule = ./nix/uml/ci-ha-node.nix;
        };
      };

    /**
      `ciTest` with one change to the deployment: `nixkube` is a nixkube module
      value, `subnet` the guest LAN (10.<subnet>.0.0/24), `foreignHost` a node
      that is not NixOS, `cache` the pynixd cache deployed (`ciTestCache`'s
      modules rather than `ciTest`'s), `migrateTo` a second nixkube module value the test redeploys with.
    */
    ciVariant =
      name:
      {
        foreignHost ? false,
        cache ? false,
        subnet,
        nixkube,
        migrateTo ? null,
        script ? ./nix/uml/ci.py,
        nodeModule ? { },
      }:
      let
        modules = if cache then ciModules.one else ciModules.two;
      in
      ciTest.override {
        name = "nixkube-ci-${name}";
        instance = kubenixCIGuest (modules ++ [ { inherit nixkube; } ]);
        migration = lib.mapNullable (to: kubenixCIGuest (modules ++ [ { nixkube = to; } ])) migrateTo;
        inherit foreignHost script nodeModule;
        lan = {
          network = "nixkube-ci-${name}";
          address = "10.${toString subnet}.0.1/24";
        };
      };

    # One guest test per store server, each a CI job: ./nix/store-server-tests.nix.
    #
    #     nix run --file . internal.ciStoreServer.pynixd-daemonless.driver -- --out ./o
    ciStoreServer = lib.mapAttrs ciVariant (import ./nix/store-server-tests.nix);

    ci-debug = pkgs.callPackage ./pkgs/ci-debug { };

    # Is every store path this manifest names actually fetchable?
    #
    # A nixkube CSI volume names an output path, so a node substitutes it and
    # can never build it. A path on no substituter is a mount that fails, and
    # the failure surfaces as `MountVolume.SetUp failed ... Failed to build
    # store path`, on a node, well away from whatever forgot to push it.
    #
    # Ask before deploying, not after. The substituter list comes from the
    # module, so this asks about the caches a node really carries.
    assert-cached = pkgs.callPackage ./pkgs/assert-cached {
      substituters = kubenixApply.config.nixkube.nixConfig.settings.substituters;
      inherit (kubenixApply.passthru) ekn;
    };

    # Does this attribute build on the machine that is asked to build it?
    arch-audit = pkgs.callPackage ./pkgs/arch-audit { };

    # Every gate CI builds, as one attribute.
    #
    # `nix build --file ./checks.nix all` is the answer to "does this pass
    # CI", and before this it was "read ci.yaml and copy six commands". A gate
    # that is not in here is a gate nobody runs by hand, so adding one to the
    # workflow and not to this set is the mistake to avoid -- which is why the
    # `check` job builds this attribute rather than listing them again.
    #
    # It holds exactly what the workflow held, so this is a refactor and not a
    # widening. treefmt stays outside it: it is checked with `git diff` against
    # a working tree, which a derivation does not have. zuban runs inside each
    # Python suite (nix/tests.nix).
    #
    # `umlImagesMatch` is the one member that builds rather than evaluates: it
    # writes two image tarballs, so on a cold store it also fetches the nix
    # image closure. That is the whole cost of this set.
    #
    #   this step, without it   69s    check job  3m25s
    #   this step, with it     168s    check job  5m13s
    #
    # Measured on runs 34856944613 and 34857619341, cold runners both. So it
    # costs about 100s against a 30 minute bound, and it earns that: the
    # failure it catches -- a tarball that does not carry the tag the DaemonSet
    # asks for -- otherwise appears as ErrImagePull, on a cluster, twenty
    # minutes after the change that caused it.
    #
    # If it ever stops being worth 100s, move it to `build-amd64`, which builds
    # the same image and so already holds the closure. Dropping it is the wrong
    # answer; nothing else asks this question.
    # `all` is `attrValues` of this set and not a second list. The list was the
    # second list, and it dropped `pynixdProbesSurviveAPush`: the check existed,
    # `nix build --file . checks.pynixdProbesSurviveAPush` passed, and the
    # `check` job never ran it, because that job builds `all`. A member added to
    # one place and not the other is silent both ways round.
    checkMembers = {
      configurationPreview = import ./nix/configuration-preview.nix {
        inherit
          pkgs
          lib
          kubenixInstance
          sources
          ;
      };
      inherit
        bundleConfigShape
        assertionsNullShape
        assertionsNeighbourScope
        assertionsOwnRefused
        builderSettingsOverride
        callerSourcesReachPynixd
        metricsPodMonitorShape
        nodeDriverReadiness
        appstarterInitIsExemptFromInjection
        hostStoreSplitsTheNodeDaemonSet
        hostStoreGcIsTheHostPodsOwn
        nodeEnableTakesTheNodeObjectsOut
        composefsImageHoldsItsClosure
        nixkubeNamesComposefsTools
        pynixdPodMonitorShape
        pynixdBindsEveryInterface
        builderJobsHaveIdsOfTheirOwn
        pynixdTakesEverySetting
        haPairRoutesEveryPort
        haPairSpreadsOverNodes
        bucketCentralInitReadsTheKey
        haBuildersLeaveASilentHolder
        podConfigRefusesSecrets
        buildPodsToggle
        nodeBuildersShape
        nodeBuildersOnHostShape
        onlyTheNodeNamesAStore
        sharedNixConfigReachesEveryPod
        nodeBuilderSettingsMerge
        loweredSandboxRefused
        controllersReadTheLoggingConfig
        pynixdProbesSurviveAPush
        sourcesAreLocked
        presentationChartIsCurrent
        builderPresentsPinnedHostKey
        switchStoreIsReadOnly
        noPrivateKeysInManifest
        probeWatchHasRbac
        umlImagesMatch
        ;
    }
    # The four Python suites, each its own member.
    #
    # **A member here is a test result, not a package.** Naming a package whose
    # build happens to run a suite answers "does the package build", and a suite
    # that stops running then looks exactly like a suite that passes.
    // pythonTests;

    checks = checkMembers // {
      all = pkgs.runCommand "nixkube-checks" {
        checks = builtins.attrValues checkMembers;
      } "printf '%s\\n' $checks > $out";
    };

    # ghanix is the schema of the workflows below: ci/workflows/*.nix.
    ghanix = (import sources.ghanix { inherit lib; }).lib;

    # The workflows that run the tests. nixidae renders each one to
    # `.github/workflows/nixkube-<name>.yml`.
    ciTestWorkflows.tests = import ./ci/workflows/tests.nix {
      inherit lib;
      ghalib = ghanix;
    };

    # `docs/presentation.dot`, drawn from the functions CSI and NRI decide
    # with. src/presentation.py imports nothing, so two files are enough.
    presentationChart = pkgs.runCommand "presentation.dot" { nativeBuildInputs = [ pkgs.python3 ]; } ''
      mkdir src
      cp ${./pkgs/nixkube/src/__init__.py} src/__init__.py
      cp ${./pkgs/nixkube/src/presentation.py} src/presentation.py
      python3 -m src.presentation > $out
    '';

    presentationChartIsCurrent = pkgs.runCommand "presentation-chart-is-current" { } ''
      if ! diff --unified ${./docs/presentation.dot} ${presentationChart}; then
        echo >&2
        echo "docs/presentation.dot and src/presentation.py disagree." >&2
        echo "Run: nix run --file . internal.presentation-chart-update" >&2
        exit 1
      fi
      touch $out
    '';

    presentation-chart-update = pkgs.writeScriptBin "presentation-chart-update" ''
      #! ${pkgs.runtimeShell}
      cp --no-preserve=mode ${presentationChart} docs/presentation.dot
    '';

  };
in
# The schema of nixidae/nixidae#1103. Every other name is under `internal`.
{
  packages = {
    inherit (nixkubePkgs) nixkube;
    inherit (internal) nixImage scratchImage;
    default = nixkubePkgs.nixkube;
  };
  inherit (internal) checks ciTestWorkflows nixosModules;
  # What a consumer wants from this repository: the module that installs
  # the driver.
  easykubenixModules.default = ./kubenix;
  docs.default = internal.nixkube-docs;
  lib = { };
  inherit internal;
}
