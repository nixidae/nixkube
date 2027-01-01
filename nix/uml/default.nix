# SPDX-License-Identifier: Apache-2.0

# nixkube on a real Kubernetes node, inside a Nix build sandbox.
#
#     nix build --file . internal.umlTest
#
# This runs the node as an ordinary process under User-Mode Linux -- no KVM,
# no root, no tap device -- so the whole thing is a derivation that passes or
# fails, and CI needs nothing but a builder.
#
# What makes that possible is `vivarium.recipes.cache`: a second guest
# serves every store path the run needs, and the node, pynixd and the host
# itself substitute from it and from nothing else, as a real cluster does
# from its binary cache.
#
# The phases are cluster, deploy, workloads, migrate, chaos (a pytest phase, one
# test per scenario), runtimes, host and report, and more beside them. By hand,
# with the guest held open on a failure:
#
#     nix run --file . internal.umlTest.driverDebug -- --out ./o
#     nix run --file . internal.umlTest.driver -- --out ./o -- -k runtime
{
  pkgs,
  lib,
  sources,
  umlImages,
  manifest,
  /*
    One cell of `umlMatrix`: `{ backend, cri, kata }` fixed here, with no
    knob for them, so an environment variable cannot make a cell run
    something other than its name says. `null` is `umlTest`, which reads
    the knobs.

    `erofs = false` refuses the guest kernel's EROFS module, so the node's
    own probe, not an option, has to pick the fallbacks. QEMU only: the UML
    kernel builds EROFS in.
  */
  matrixCell ? null,
  # Where ../../default.nix keeps this run. The source rollout's repository
  # evaluates the same run, from there.
  attrPath ? [
    "internal"
    "umlTest"
  ],
}:
let
  vivariumSet = import sources.vivarium { inherit pkgs sources; };
  vivarium = vivariumSet.lib;

  # The rendered manifest, and the root of everything the node needs.
  #
  # `nixkube.discardStringContext = false` (see ./manifest.nix) keeps the
  # string context on the DaemonSet's store paths, so the node environment is
  # in this file's closure. Naming it in `settings` pulls the closure into
  # the sandbox, and `vivarium.lateClosure` below registers it, which is
  # what makes Nix inside the guest agree the paths are real.
  manifestFile = manifest.manifestYAMLFile;

  probes = pkgs.callPackage ./probe.nix { inherit (sources) dinix; };

  # `nixkube.hostMountPath` in ./manifest.nix. The driver's own paths are
  # relative to it, and `settings.hostMountPath` below tells the test where
  # to look for them.
  hostMountPath = "/nixkube";

  # What the cache guest serves: the manifest, whose closure carries the
  # node environment; the probes, whose closures carry what they run; and
  # what a workload asks the driver to mount. The host systems join them
  # below, where the booted guest is known.
  cacheRoots = [
    manifestFile
    probes.ro
    probes.rw
    pkgs.hello
    # The input of phases/buildpods.py's build in a farm pod: central realises it from here.
    pkgs.busybox
  ];

  # What both nodes share. kubeadm hands the worker the control plane's
  # KubeletConfiguration, so `kubeletSettings` reaches both from here.
  nodeBase = index: role: {
    # NRI's fix for removing a variable, which a build pod's builder needs (phases/nriprobe.py).
    nixpkgs.overlays = [
      (_: prev: {
        containerd = prev.containerd.overrideAttrs (old: {
          patches = (old.patches or [ ]) ++ [ ./containerd-nri-remove-env.patch ];
        });
      })
    ];

    services.vivarium-k8s = {
      enable = true;
      inherit role;

      # A Lease renewal every 1.25 s, not 10 s: the host phase confirms a
      # switch by one.
      kubeletSettings.nodeLeaseDurationSeconds = 5;

      # There is no registry. Every image the DaemonSet names is imported
      # into containerd before kubelet starts; ./images.nix checks that the
      # tags match what the manifest asks for.
      extraImages = umlImages.tarballs;

      # nixkube's other mount path. The node DaemonSet asks containerd for
      # an NRI connection whether or not containerd is listening, and gets
      # no error when it is not -- so without this the plugin waits, the
      # pods that need it start without a /nix, and nothing says why.
      nri = true;
    };

    vivarium = {
      cpus = 4;
      diskSize = lib.mkDefault 4096;
      lan = {
        network = "nixkube";
        address = "10.103.0.${toString index}/24";
      };
    };

    # What the sidecar images point into the store, named where Nix can see
    # it. Their layers are gzipped, so nothing else says these paths are
    # needed, and a container whose entrypoint is missing fails in runc
    # rather than anywhere informative. See ./images.nix. Registered, not in
    # the system: a system the host phase switches to carries its closure.
    vivarium.nixDatabase.extraRoots = map (path: "${path}") umlImages.runtimeInputs;

    # For looking around by hand when something fails. The pods get their own
    # configuration from the ConfigMap the manifest carries, not from this.
    nix.settings.experimental-features = [
      "nix-command"
      "flakes"
    ];

    # The chaos scenarios compare what the driver left on the node against
    # what the node says is still alive, and both answers are JSON.
    environment.systemPackages = [ pkgs.jq ];
  };

  cpNode = {
    imports = [ (nodeBase 1 "control-plane") ];

    # One, for pynixd's `nix-store` claim. The StorageClass it creates is
    # `standard`, annotated as the cluster default, which is what
    # `nixkube.pynixd.storageClassName = null` asks for. `bring_up`
    # applies it. Issue #49. Only here: a volume on the worker could bind
    # the claim and hold pynixd on a node it cannot schedule on.
    services.vivarium-k8s.persistentVolumes = 1;

    vivarium = {
      /*
        Measured, with MemTotal - MemAvailable sampled every 2s over a
        whole run (2026-09-30, QEMU): the working set peaks at 1.56 GiB,
        in `runtimes`, and anonymous memory at 822 MiB. At 8192M the host
        still paid 6.3 GB, because a guest fills its RAM with page cache
        and keeps it. At 2048M the run passed and the host paid 2.0 GB,
        but MemFree fell to 64 MiB against kubelet's 50Mi eviction line.
        So this is the lowest that passed, plus a few percent.

        The Kata cells pass at 2200M too (2026-10-01): the working set
        peaks at 1.46 GiB with CRI-O and 1.53 GiB with containerd, in
        `runtimes`, and MemFree bottoms at 64 MiB, as without Kata.

        The same for both backends. vivarium issue #19 is swap, which
        would let this sit nearer the working set.

        The host phase's source rollout needs more, on this node: the
        controller evaluates both systems, and pynixd and a builder each
        hold the inputs of their toplevels. The builder mounts its store
        through the node DaemonSet, which runs here only.

        No `nixDatabase` here. `lateClosure` registers what the phases read
        on the node: the manifest and both probes. What the node runs it
        fetches from the cache guest.
      */
      # `NIXKUBE_BUILDPOD_STRESS=1`: room for dozens of build pods at once (`build-pod-store.nix`). With it, run
      # the driver with `--cpus cp=12 --break end`, then `vivarium ctl inject stress_buildpods.py`.
      memory = if builtins.getEnv "NIXKUBE_BUILDPOD_STRESS" == "1" then "16384M" else "4096M";
      diskSize = 10240;
    };
  };

  /*
    A second NixOS node, for the host phase to roll out across two nodes.
    `phases/cluster.py` taints it, so every other phase runs on `cp` alone;
    the switch Jobs name their node and tolerate every taint, and the node
    DaemonSet tolerates it too, because the Jobs run from the store it
    mounts. It runs kubelet, the CRI, the node DaemonSet and those Jobs, so
    vivarium's worker size fits.
  */
  workerNode =
    { config, ... }:
    let
      qemu = config.vivarium.backend == "qemu";
    in
    {
      imports = [
        (nodeBase 2 "worker")
        ../host.nix
      ];
      vivarium.memory = "1280M";
      # The host phase reboots it into a system whose kubelet never comes
      # up, and systemd-boot must fall back. Firmware boots are QEMU's.
      vivarium.efi = qemu;
      nixkube.host.bootAssessment.enable = qemu;
      boot.loader.systemd-boot.bootCounting.tries = 2;
    };

  /*
    A booted guest plus one file, for the host phase to switch to and
    back from. The switch then changes that file, and no unit the cluster
    runs on. `extendModules` on the guest `mkTest` booted, so it carries
    everything that guest does -- the cache recipe's interface and
    substituter included.
  */
  hostNext =
    node: extra:
    (node.extendModules {
      modules = [
        { environment.etc."nixkube-host-generation".text = "next\n"; }
        extra
      ];
    }).config.system.build.toplevel;

  # Another initrd, which only a boot picks up: the controller drains the
  # node and reboots it. The cache serves the closure, and QEMU loads the
  # kernel and initrd from the host's store, so both are in the run's.
  hostReboot =
    node:
    hostNext node {
      boot.initrd.systemd.contents."/etc/nixkube-reboot".text = "reboot\n";
    };

  # Another initrd and a kubelet that never starts: the Node is never Ready
  # on that boot, the boot assessment fails each try, and systemd-boot
  # falls back to `hostReboot`.
  hostBadBoot =
    node:
    hostNext node {
      boot.initrd.systemd.contents."/etc/nixkube-reboot".text = "bad\n";
      systemd.services.kubelet.serviceConfig.ExecStart =
        lib.mkForce "${lib.getExe' pkgs.coreutils "sleep"} infinity";
    };

  # The system the source rollout builds: no cache has it.
  hostBuilt =
    node: (node.extendModules { modules = [ ./host-built.nix ]; }).config.system.build.toplevel;

  # A kubelet that starts and never renews its Lease. switch-to-configuration
  # succeeds, no pod runs afterwards, and only the host's timer reverts. A
  # kubelet that fails to start would take the switch Job's own revert
  # instead, and leave the timer untested.
  hostBroken =
    cp:
    hostNext cp {
      systemd.services.kubelet.serviceConfig.ExecStart =
        lib.mkForce "${lib.getExe' pkgs.coreutils "sleep"} infinity";
    };

  # The RuntimeClasses besides runc a pod here can ask for. gVisor runs only
  # under QEMU and containerd; see `services.vivarium-k8s.runtimes`.
  runtimesFor =
    {
      backend,
      cri,
      kata,
    }:
    [
      "crun"
      "youki"
    ]
    ++ lib.optional (backend != "uml" && cri == "containerd") "runsc"
    ++ lib.optional kata "kata";

  cpFor =
    {
      cri,
      kata,
      nested ? kata,
    }:
    { config, ... }:
    {
      imports = [ cpNode ];
      services.vivarium-k8s = {
        inherit cri;
        runtimes = runtimesFor {
          inherit (config.vivarium) backend;
          inherit cri kata;
        };
      };
      vivarium.nestedVirtualization = nested;
    };

  # "kubelet restarts,runtime" to `-k "kubelet-restarts or runtime"`,
  # the ids nix/uml/chaos/ gives the scenarios.
  scenarioFilter =
    text:
    lib.optionals (text != "") [
      "-k"
      (lib.concatMapStringsSep " or " (s: lib.replaceStrings [ " " ] [ "-" ] (lib.trim s)) (
        lib.filter (s: lib.trim s != "") (lib.splitString "," text)
      ))
    ];

  # "cluster,deploy,host" keeps those phases and the `always` ones. An edge to
  # a dropped phase becomes edges to what that phase was after, so `host`,
  # after `runtimes`, still runs after `deploy`. Dropping the edge leaves
  # `host` with none, and `--break host` then pauses before `cluster`. "boot"
  # is vivarium's own and always there.
  phaseFilter =
    text: phases:
    let
      wanted = map lib.trim (lib.filter (s: lib.trim s != "") (lib.splitString "," text));
      unknown = lib.filter (name: !phases ? ${name}) wanted;
      kept = lib.filterAttrs (name: phase: lib.elem name wanted || phase.always or false) phases;
      through =
        name:
        lib.concatMap (a: if a == "boot" || kept ? ${a} then [ a ] else through a) phases.${name}.after;
    in
    if text == "" then
      phases
    else if unknown != [ ] then
      throw "NIXKUBE_UML_PHASES names unknown phases: ${lib.concatStringsSep ", " unknown}; known: ${lib.concatStringsSep ", " (lib.attrNames phases)}"
    else
      lib.mapAttrs (name: phase: phase // { after = lib.unique (through name); }) kept;
in
vivarium.mkTest (
  { config, systems, ... }:
  let
    backend = if matrixCell != null then matrixCell.backend else config.resolved.backend.value;
    cri = if matrixCell != null then matrixCell.cri else config.resolved.cri.value;
    kata = if matrixCell != null then matrixCell.kata else config.resolved.kata.value == "1";
    nested = matrixCell.nested or kata;
    hostStore = manifest.config.nixkube.hostStore.enable;
    hostBuilders = manifest.config.nixkube.nodeBuilders.hostStore.enable;
    nodeBuilders = manifest.config.nixkube.nodeBuilders.enable;
    builderVolumes = lib.optional (
      manifest.config.nixkube.nodeBuilders.volume.size or null != null
    ) ./builder-volumes.nix;
    erofs = if matrixCell != null then matrixCell.erofs or true else true;
    hostSource = import ./host-source.nix {
      inherit
        pkgs
        lib
        sources
        attrPath
        ;
      knobs = lib.mapAttrs (_: knob: knob.value) config.resolved;
    };
  in
  {
    name =
      if matrixCell != null then
        "nixkube-${backend}-${cri}${lib.optionalString kata "-kata"}"
      else
        "nixkube";

    vivarium.recipes.kubernetes.enable = true;
    vivarium.recipes.cache = {
      enable = true;
      roots = map toString (
        cacheRoots
        ++ [
          (hostNext systems.cp { })
          (hostNext systems.worker { })
          (hostBroken systems.cp)
          (hostReboot systems.worker)
          (hostBadBoot systems.worker)
          hostSource.repository
          hostSource.tree
          # Every input of the toplevel, and not the toplevel.
          (hostBuilt systems.cp).inputDerivation
          (hostBuilt systems.worker).inputDerivation
        ]
        ++ hostSource.roots
      );
    };

    # What every phase and the chaos tests import: waits, probes, checks.
    # Not `lib/`, which .gitignore takes for a Python build directory.
    # The kr8s they use comes with vivarium's Kubernetes recipe.
    pythonPath = [ ./helpers ];

    knobs = {
      /*
        Which chaos scenarios to run, by name, comma separated.

        Empty runs all nine, which is what CI wants and what takes most of
        the run. Iterating on one costs the cluster and that scenario:

            NIXKUBE_UML_SCENARIOS=runtime nix build --file . internal.umlTest

        By hand, `-k` does the same without a new evaluation:

            nix run --file . internal.umlTest.driver -- --out ./o -- -k runtime
      */
      scenarios = {
        env = "NIXKUBE_UML_SCENARIOS";
        default = "";
        description = "chaos scenarios to run, by name; empty is all";
      };
      /*
        Which phases to run, by name, comma separated; `report` always runs.
        Empty runs all, which is the gate before landing. The `after` edges
        only order the phases, so name what a phase needs as well:

            NIXKUBE_UML_PHASES=cluster,deploy,host nix build --file . internal.umlTest
      */
      phases = {
        env = "NIXKUBE_UML_PHASES";
        default = "";
        description = "phases to run, by name; empty is all";
      };
    }
    // lib.optionalAttrs (matrixCell == null) {

      /*
        QEMU by default, so `nix build --file . internal.umlTest` is the machine CI
        runs and the one a developer runs.

        A UML guest is one process and one CPU whatever `cpus` says, which
        is what makes it work inside a build sandbox and what makes it slow
        here: this test is a control plane, a CSI driver, an NRI plugin and
        nine chaos scenarios. Measured under QEMU at four processors: 13.4
        minutes for all nine, and the guest boots in 8.5s.

        `NIXKUBE_UML_BACKEND=uml` is the same test on the other machine, for
        a host with no /dev/kvm -- a builder without one refuses to build the
        QEMU variant rather than failing it.
      */
      backend = {
        env = "NIXKUBE_UML_BACKEND";
        default = "qemu";
        description = "qemu, or uml where there is no /dev/kvm";
      };

      /*
        The CRI the node runs: containerd, or crio. The same test either
        way, which is the question issue #74 asks of CRI-O.

            NIXKUBE_UML_CRI=crio nix build --file . internal.umlTest
      */
      cri = {
        env = "NIXKUBE_UML_CRI";
        default = "containerd";
        description = "containerd or crio";
      };

      /*
        Kata Containers as a further RuntimeClass, on either CRI. It starts
        a VM per pod, so the host needs nested virtualization, and a GitHub
        runner has none: by hand only.

            NIXKUBE_UML_KATA=1 NIXKUBE_UML_CRI=crio nix build --file . internal.umlTest
      */
      kata = {
        env = "NIXKUBE_UML_KATA";
        default = "";
        description = "1 to offer Kata Containers";
      };
    };

    inherit backend;

    phases = phaseFilter config.resolved.phases.value (
      {
        cluster = {
          script = ./phases/cluster.py;
          after = [ "boot" ];
        };
        deploy = {
          script = ./phases/deploy.py;
          after = [ "cluster" ];
        };
        workloads = {
          script = ./phases/workloads.py;
          after = [ "deploy" ];
        };
        # After workloads: it rolls the node DaemonSet twice, and a roll while
        # the manifest's Jobs mount their volumes fails them (measured).
        buildpods = {
          script = ./phases/buildpods.py;
          after = [ "workloads" ];
        };
        # After buildpods, which rolls the node DaemonSet: a roll would end the asking pod.
        storerequests = {
          script = ./phases/storerequests.py;
          after = [ "buildpods" ];
        };
        # Central's GC roots from objects. It restarts central. nixidae/nixidae#1223.
        gcroots = {
          script = ./phases/gcroots.py;
          after = [ "storerequests" ];
        };
        # Whether an NRI plugin can make a container into Nix's sandbox.
        # Off `deploy`, so nixkube's own plugin is there as well.
        nriprobe = {
          script = ./phases/nriprobe.py;
          after = [ "deploy" ];
        };
        # After chaos, so a scheduler that picks chaos first cannot leave
        # these waiting behind a breakpoint on it.
        runtimes = {
          script = ./phases/runtimes.py;
          after = [ "chaos" ];
        };
        host = {
          script = ./phases/host.py;
          after = [ "runtimes" ];
        };
        chaos = {
          pytest = {
            tests = ./chaos;
            args = scenarioFilter config.resolved.scenarios.value;
          };
          after = [ "migrate" ];
        };
        # After the phases that roll the DaemonSet or need its pods up: it takes the node pods down twice.
        migrate = {
          script = ./phases/migrate.py;
          after = [
            "buildpods"
            "storerequests"
          ]
          ++ lib.optional hostStore "hoststore";
        };
        report = {
          script = ./phases/report.py;
          after = [ "host" ];
          always = true;
        };
      }
      // lib.optionalAttrs hostStore {
        # The node shares the guest's own /nix: a NixOS host. Issue #25.
        hoststore = {
          script = ./phases/hoststore.py;
          after = [ "workloads" ];
        };
      }
      // lib.optionalAttrs hostBuilders {
        # Node builders that write the node's own store. nixidae/nixidae#2310.
        hostbuilders = {
          script = ./phases/hostbuilders.py;
          after = [ "deploy" ];
        };
      }
      // lib.optionalAttrs (nodeBuilders && !hostBuilders) {
        # The builder that stays on each node. nixidae/nixidae#1544.
        nodebuilders = {
          script = ./phases/nodebuilders.py;
          after = [ "deploy" ];
        };
        # Last of the two: it reboots worker.
        nodedrain = {
          script = ./phases/nodedrain.py;
          after = [ "nodebuilders" ];
        };
      }
      // lib.optionalAttrs (builderVolumes != [ ]) {
        besteffort = {
          script = ./phases/besteffort.py;
          after = [ "deploy" ];
        };
      }
    );

    nodes.cp = {
      imports = [
        (cpFor { inherit cri kata nested; })
      ]
      ++ builderVolumes
      ++ lib.optionals hostBuilders [
        ./build-slice.nix
        # phases/hostbuilders.py makes the store's database look older.
        { environment.systemPackages = [ pkgs.sqlite ]; }
      ]
      ++ lib.optional (!erofs) {
        # What a kernel without EROFS answers: `mount -t erofs` finds no
        # filesystem, as on Talos and GKE's COS.
        boot.extraModprobeConfig = "install erofs ${pkgs.coreutils}/bin/false";
      };
    };
    nodes.worker = {
      imports = [ workerNode ] ++ builderVolumes ++ lib.optional hostBuilders ./build-slice.nix;
      # A node builder keeps 1 GiB free here, so 1280M leaves its builds nothing.
      vivarium.memory = lib.mkIf nodeBuilders (lib.mkForce "3072M");
      services.vivarium-k8s = { inherit cri; };
    };
    # The source rollout's git repository, over dumb HTTP.
    nodes.cache = {
      # pynixd substitutes the inputs of two systems, 16 NARs at a time.
      # harmonia then holds about 250 MB, and the kernel killed it at 512M.
      vivarium.memory = "1024M";
      services.nginx = {
        enable = true;
        virtualHosts.git = {
          listen = [
            {
              addr = "0.0.0.0";
              inherit (hostSource) port;
            }
          ];
          root = "${hostSource.repository}";
          extraConfig = ''
            auth_basic git;
            auth_basic_user_file ${hostSource.htpasswd};
          '';
        };
      };
      networking.firewall.allowedTCPPorts = [ hostSource.port ];
    };

    # What the phases read on the nodes; the rest of `settings` is data.
    defaults =
      { settings, ... }:
      {
        vivarium.lateClosure = [
          settings.manifest
          settings.probeRo
          settings.probeRw
          settings.probeResult
          settings.probeBundleJob
          settings.probeBundleCsi
          settings.probeBundleRollout
          settings.probeRootInit
          settings.residentCat
          settings.workloadStorePath
          settings.buildPodSeccomp
          settings.busybox
          settings.launcher
          settings.nriProbe
          settings.storeRequest
          settings.nix
        ];
      };

    settings = {
      manifest = "${manifestFile}";
      # One pod using both mount paths, with a generated name, created after
      # the driver is up and again after each thing that breaks it. See
      # ./probe.nix.
      probeRo = "${probes.ro}";
      probeRw = "${probes.rw}";
      # A pod whose command is under /nix/var/result alone.
      probeResult = "${probes.result}";
      # NixKubeBundles: a Job's, and a Deployment's across a rollout.
      probeBundleJob = "${probes.bundle.job}";
      probeBundleCsi = "${probes.bundle.csi}";
      probeBundleRollout = "${probes.bundle.rollout}";
      # A scratch container's root init from its NixKubeBundle (RFC-009 Proposal 7).
      probeRootInit = "${probes.bundle.rootInit}";

      # What to run inside the resident pod to ask whether it still has what
      # it was given. The first only resolves through the CSI volume; the
      # second prints the mount table the NRI plugin wrote. `/mnt/csi` is the
      # same literal ./workloads.nix and ./probe.nix use.
      residentHello = "/mnt/csi${lib.getExe pkgs.hello}";
      # From the resident's *own* closure, not the node's. The NRI mount is a
      # narrowed /nix holding what that container needs and nothing else --
      # which is the point of nixkube -- so a binary from anywhere else is not
      # in there. Measured: busybox was not, and the exec failed with "no such
      # file or directory" on a path the node certainly has.
      residentCat = "${lib.getExe' pkgs.coreutils "cat"}";

      # Where the driver's own state lands on the node -- see CSI_ROOT in
      # pkgs/nixkube/src/constants.py, which is a path inside the node
      # container, and this is what its /nix comes from.
      inherit hostMountPath;
      kubernetesVersion = pkgs.kubernetes.version;
      # What a workload will ask the CSI driver to mount. A store path this
      # file names is a path the sandbox has.
      workloadStorePath = "${pkgs.hello}";
      # What the node DaemonSet installs, and where. phases/buildpods.py.
      buildPodSeccomp = "${pkgs.pynixd-builder-seccomp}";
      buildPodSeccompProfile = manifest.config.nixkube.buildPods.seccompProfile;
      # The farm pod's shell (phases/buildpods.py): the NRI plugin gives it this closure.
      busybox = "${pkgs.busybox}";
      # The build container's first process on the NRI store route (phases/buildpods.py).
      launcher = lib.getExe pkgs.pynixd-launcher;
      # The requester a container runs to ask for store paths (phases/storerequests.py). Standard library only.
      storeRequest = "${pkgs.writeScript "nixkube-store-request" (
        "#!${pkgs.python3}/bin/python3 -I\n" + builtins.readFile ../../pkgs/nixkube/src/store_request.py
      )}";
      # The asking container loads the answer's registration into its pod store's database
      # (phases/storerequests.py), as a nested worker's guest does.
      nix = "${pkgs.nix}";
      # A second NRI plugin that rewrites one container (phases/nriprobe.py).
      nriProbe = "${pkgs.writeScript "nri-probe" (
        "#!${pkgs.nixkube.venv}/bin/python -I\n" + builtins.readFile ./nri-probe.py
      )}";
      workloadImage = "vivarium.test/busybox:1";
      runtimes = runtimesFor { inherit backend cri kata; };
      inherit cri;
      # How the node presents a CSI volume and an NRI /nix: composefs where
      # the manifest asks for it and the kernel has EROFS. The workloads
      # phase checks every CSI mount, and each probe its NRI /nix.
      csiComposefs = manifest.config.nixkube.csi.composefs && erofs;
      nriComposefs = manifest.config.nixkube.nri.composefs && erofs;
      # Whether the node runs from the guest's own /nix, and so which
      # DaemonSet serves it. Issue #25.
      inherit hostStore;
      nodeDaemonSet = if hostStore then "nix-node-host" else "nix-node";
      # Strings without context, so they are not in the run's closure: the
      # host phase has to fetch these from the cache guest, as a real host
      # would.
      hostNext = lib.mapAttrs (_: node: builtins.unsafeDiscardStringContext "${hostNext node { }}") {
        inherit (systems) cp worker;
      };
      hostBroken = builtins.unsafeDiscardStringContext "${hostBroken systems.cp}";
      hostReboot = {
        cp = builtins.unsafeDiscardStringContext "${hostNext systems.cp { }}";
        worker = builtins.unsafeDiscardStringContext "${hostReboot systems.worker}";
      };
      # Null where the worker has no systemd-boot to fall back with.
      hostBadBoot =
        if systems.worker.config.vivarium.efi then
          builtins.unsafeDiscardStringContext "${hostBadBoot systems.worker}"
        else
          null;
      hostBuilt = lib.mapAttrs (_: node: builtins.unsafeDiscardStringContext "${hostBuilt node}") {
        inherit (systems) cp worker;
      };
      hostSource = {
        inherit (hostSource) url user password;
        rev = builtins.unsafeDiscardStringContext "${hostSource.repository}/rev";
        tree = builtins.unsafeDiscardStringContext "${hostSource.tree}";
      };
    };
  }
)
