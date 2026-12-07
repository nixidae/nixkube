# SPDX-License-Identifier: Apache-2.0

# One pod that uses both of nixkube's mount paths, created by the test rather
# than applied with the manifest.
#
# Created, and not applied, for two reasons.
#
# The chaos scenarios all ask the same question after they break something:
# can a pod still start? A pod that was already running does not answer it --
# it has its mounts already. So each scenario creates one of these, reads it,
# and deletes it. `generateName` is what lets that happen again and again,
# and an object in a manifest cannot have one: `kubectl apply` needs a name.
#
# The other reason is a race, and it is the reason the NRI containers moved
# here out of ./workloads.nix. A pod with a CSI volume waits for the driver
# by construction -- kubelet cannot publish the volume until the driver
# registers. A pod that only wants NRI waits for nothing. Applied with the
# manifest, it starts while the DaemonSet is still running its init
# container, the plugin never sees it, and it gets no /nix.
#
# In a real cluster that pod then fails, because there is no /nix to run
# from. Here it does not: vivarium binds /nix/store into every
# container, so it runs and proves nothing. Creating the pod after the
# driver is Ready is what makes the NRI answer mean something.
{
  pkgs,
  lib,
  dinix,
}:
let
  system = pkgs.stdenv.hostPlatform.system;
  scratch = "ghcr.io/nixidae/nixkube/scratch:1.0.2";
  wroteMarker = "nixkube-probe-wrote-nix";
  bin = "${pkgs.busybox}/bin";

  # Reached through the volume, and nowhere else -- /nix/store is bound into
  # every container in this guest, so a command under /nix/store would run
  # with the driver switched off. See ./workloads.nix.
  mountPath = "/mnt/csi";

  probe =
    {
      name,
      annotations ? { },
      # Also write into /nix, as the container's root, and say so.
      write ? false,
    }:
    pkgs.writeText "nixkube-probe-${name}.json" (
      builtins.toJSON {
        apiVersion = "batch/v1";
        kind = "Job";
        metadata = {
          generateName = "probe-${name}-";
          namespace = "nixkube";
          labels."app.kubernetes.io/component" = "uml-probe";
        };
        spec = {
          backoffLimit = 0;
          template = {
            metadata = lib.optionalAttrs (annotations != { }) { inherit annotations; };
            spec = {
              restartPolicy = "Never";
              containers = [
                # The CSI path: a volume the pod asked for, at the path it
                # asked for it. Only the driver can put a file there.
                {
                  name = "csi";
                  image = scratch;
                  imagePullPolicy = "Never";
                  command = [ "${mountPath}${lib.getExe pkgs.hello}" ];
                  volumeMounts = [
                    {
                      name = "store";
                      inherit mountPath;
                    }
                  ];
                }
                # The NRI path: no volume, a store path in the command, and
                # its own mount table as the answer. A mount point of
                # exactly `/nix` is the plugin's work and nobody else's.
                {
                  name = "nri";
                  image = scratch;
                  imagePullPolicy = "Never";
                  # And its uid map, which says whether the pod has a user
                  # namespace of its own; see `hostUsers` in the probe.
                  command =
                    if write then
                      [
                        "${pkgs.busybox}/bin/sh"
                        "-c"
                        # Issue #1218: in a user namespace the mount was
                        # read-write and every file in it nobody's.
                        "${bin}/cat /proc/self/mountinfo /proc/self/uid_map; ${bin}/mkdir /nix/store/nixkube-probe && ${bin}/touch /nix/var/nix/db/nixkube-probe && echo ${wroteMarker}"
                      ]
                    else
                      [
                        "${pkgs.busybox}/bin/cat"
                        "/proc/self/mountinfo"
                        "/proc/self/uid_map"
                      ];
                }
              ];
              volumes = [
                {
                  name = "store";
                  csi = {
                    driver = "nixkube";
                    readOnly = true;
                    volumeAttributes.${system} = "${pkgs.hello}";
                  };
                }
              ];
            };
          };
        };
      }
    );
in
{
  ro = probe { name = "ro"; };

  # The same, read-write. The plugin builds this one as an overlay rather
  # than a clone of the node's /nix, and the mount options say which
  # happened -- the filesystem type cannot, because the guest's own /nix is
  # an overlay too.
  rw = probe {
    name = "rw";
    annotations."nixkube/pod-rw" = "true";
    write = true;
  };

  # `nixkube.nixidae.org/result`: the command names no store path, only
  # /nix/var/result, which nothing but the plugin makes. The entry for the
  # other system is a path no store holds, so a node that fetched it would
  # fail the build. The store mount reads from the result, which the mount
  # worker resolves inside the container.
  result =
    let
      other = if system == "x86_64-linux" then "aarch64-linux" else "x86_64-linux";
      package = pkgs.symlinkJoin {
        name = "nixkube-probe-result";
        paths = [
          pkgs.hello
          pkgs.busybox
        ];
      };
    in
    pkgs.writeText "nixkube-probe-result.json" (
      builtins.toJSON {
        apiVersion = "batch/v1";
        kind = "Job";
        metadata = {
          generateName = "probe-result-";
          namespace = "nixkube";
          labels."app.kubernetes.io/component" = "uml-probe";
        };
        spec = {
          backoffLimit = 0;
          template = {
            metadata.annotations = {
              "nixkube.nixidae.org/result" = builtins.toJSON {
                result = {
                  ${system} = "${package}";
                  ${other} = "/nix/store/00000000000000000000000000000000-not-on-this-node";
                };
              };
              "nixkube/result" = "/opt/hello=/nix/var/result/bin/hello";
            };
            spec = {
              restartPolicy = "Never";
              containers = [
                {
                  name = "result";
                  image = scratch;
                  imagePullPolicy = "Never";
                  command = [
                    "/nix/var/result/bin/sh"
                    "-c"
                    "/nix/var/result/bin/readlink /nix/var/result; /nix/var/result/bin/hello && /opt/hello"
                  ];
                }
              ];
            };
          };
        };
      }
    );

  # StorePaths (RFC-009 Proposal 6): the spec names no store path, only
  # placeholders, and NRI replaces them with this system's entries. `$(HELLO)`
  # is the kubelet's expansion of the env value, which reaches NRI as the
  # placeholder; `$HELLO` is the shell's, of the env NRI replaced. The other
  # system's entries are paths no store holds.
  #
  # `job`: one resource and a Job. `rollout`: a Deployment moved from
  # resource `a` to `b`, as a change to a package moves its hash.
  storePaths =
    let
      other = if system == "x86_64-linux" then "aarch64-linux" else "x86_64-linux";
      missing = "/nix/store/00000000000000000000000000000000-not-on-this-node";
      storePaths =
        name: extra:
        import ../storepaths.nix { inherit lib; } {
          inherit name;
          namespace = "nixkube";
          systems = {
            ${system} = {
              SH = "${pkgs.busybox}/bin/sh";
              SLEEP = "${pkgs.busybox}/bin/sleep";
              HELLO = lib.getExe pkgs.hello;
              result = pkgs.hello;
            }
            // extra;
            ${other} = {
              SH = "${missing}/bin/sh";
              SLEEP = "${missing}/bin/sleep";
              HELLO = "${missing}/bin/hello";
              result = missing;
            };
          };
        };
      container = paths: then': {
        name = "storepaths";
        image = scratch;
        imagePullPolicy = "Never";
        env =
          map
            (name: {
              inherit name;
              value = paths.placeholder name;
            })
            [
              "HELLO"
              "SLEEP"
            ];
        command = [
          (paths.placeholder "SH")
          "-c"
          "$(HELLO) && \"$HELLO\" && /nix/var/result/bin/hello${then'}"
        ];
      };
      job = storePaths "probe-job" { };
      csi = storePaths "probe-csi" { };
      a = storePaths "probe-rollout" { };
      b = storePaths "probe-rollout" { VARIANT = pkgs.writeText "nixkube-probe-variant-b" "b"; };
      deployment = paths: {
        apiVersion = "apps/v1";
        kind = "Deployment";
        metadata = {
          name = "probe-storepaths-rollout";
          namespace = "nixkube";
          labels."app.kubernetes.io/component" = "uml-probe";
        };
        spec = {
          replicas = 1;
          revisionHistoryLimit = 1;
          selector.matchLabels.app = "probe-storepaths-rollout";
          template = {
            metadata = {
              labels.app = "probe-storepaths-rollout";
              inherit (paths) annotations;
            };
            spec = {
              terminationGracePeriodSeconds = 1;
              containers = [ (container paths " && exec \"$SLEEP\" 3600") ];
            };
          };
        };
      };
    in
    {
      job = pkgs.writeText "nixkube-probe-storepaths-job.json" (
        builtins.toJSON {
          inherit (job) resource;
          job = {
            apiVersion = "batch/v1";
            kind = "Job";
            metadata = {
              generateName = "probe-storepaths-job-";
              namespace = "nixkube";
              labels."app.kubernetes.io/component" = "uml-probe";
            };
            spec = {
              backoffLimit = 0;
              template = {
                metadata = { inherit (job) annotations; };
                spec = {
                  restartPolicy = "Never";
                  containers = [ (container job "") ];
                };
              };
            };
          };
        }
      );
      # CSI: the volume is the container's /nix, and holds the entry
      # `storePathsKey` names, linked at /nix/var/result. NRI leaves a
      # container whose /nix is mounted alone, so nothing is replaced here.
      csi = pkgs.writeText "nixkube-probe-storepaths-csi.json" (
        builtins.toJSON {
          inherit (csi) resource;
          job = {
            apiVersion = "batch/v1";
            kind = "Job";
            metadata = {
              generateName = "probe-storepaths-csi-";
              namespace = "nixkube";
              labels."app.kubernetes.io/component" = "uml-probe";
            };
            spec = {
              backoffLimit = 0;
              template = {
                metadata = { inherit (csi) annotations; };
                spec = {
                  restartPolicy = "Never";
                  containers = [
                    {
                      name = "storepaths";
                      image = scratch;
                      imagePullPolicy = "Never";
                      command = [ "/nix/var/result/bin/hello" ];
                      volumeMounts = [
                        {
                          name = "nix";
                          mountPath = "/nix";
                          subPath = "nix";
                        }
                      ];
                    }
                  ];
                  volumes = [
                    {
                      name = "nix";
                      csi = {
                        driver = "nixkube";
                        readOnly = true;
                        volumeAttributes.storePathsKey = "result";
                      };
                    }
                  ];
                };
              };
            };
          };
        }
      );
      # Root init (RFC-009 Proposal 7): a scratch container as uid 1000 gets
      # its accounts, /tmp, its home and /bin/sh from NRI, with no init
      # process. `userns` and `host` run with `hostUsers` false and true,
      # `readonly` under `readOnlyRootFilesystem`. `refused` asks for a
      # chown on an emptyDir, which NRI refuses: a volume is not the root
      # filesystem's. `registry` and `registry-v6` name the resource through
      # `image` on nixkube's loopback registry, with no annotation, and pull
      # it each time; `missing` names a resource that is not there, which the
      # registry answers 404 (nixidae/nixidae#1878).
      rootInit =
        let
          sh = "${pkgs.busybox}/bin/sh";
          rootInit = import ../rootinit.nix { inherit lib dinix; };
          resource =
            name: modules:
            import ../storepaths.nix { inherit lib; } {
              inherit name;
              namespace = "nixkube";
              systems.${system} = {
                SH = sh;
                result = pkgs.busybox;
              };
              init.${system} = rootInit {
                inherit pkgs;
                modules = [
                  {
                    rootInit = {
                      users.app = {
                        uid = 1000;
                        gid = 1000;
                      };
                      groups.app.gid = 1000;
                      links."/bin/sh" = sh;
                      links."/tmp/sh" = sh;
                      mustExist."/data".kind = "dir";
                    };
                  }
                ]
                ++ modules;
              };
            };
          good = resource "probe-rootinit" [ { rootInit.dirs."/data".mode = "0777"; } ];
          bad = resource "probe-rootinit-refused" [
            {
              rootInit.dirs."/data" = {
                mode = "0700";
                uid = 1000;
              };
            }
          ];
          paths = [
            "/etc/passwd"
            "/etc/shadow"
            "/tmp"
            "/var/tmp"
            "/home/app"
            "/root"
            "/bin/sh"
            "/tmp/sh"
            "/data"
          ];
          job =
            res: name:
            {
              hostUsers,
              readOnly ? false,
              registryHost ? null,
            }:
            {
              apiVersion = "batch/v1";
              kind = "Job";
              metadata = {
                generateName = "probe-rootinit-${name}-";
                namespace = "nixkube";
                labels."app.kubernetes.io/component" = "uml-probe";
              };
              spec = {
                backoffLimit = 0;
                template = {
                  # The map form: this container takes the resource by name.
                  metadata.annotations = lib.optionalAttrs (registryHost == null) {
                    "nixkube.nixidae.org/paths" = builtins.toJSON { app = res.name; };
                  };
                  spec = {
                    inherit hostUsers;
                    restartPolicy = "Never";
                    containers = [
                      {
                        name = "app";
                        image =
                          if registryHost == null then scratch else "${registryHost}:13337/storepaths/nixkube/${res.name}";
                        imagePullPolicy = if registryHost == null then "Never" else "Always";
                        securityContext = {
                          runAsUser = 1000;
                          runAsGroup = 1000;
                          readOnlyRootFilesystem = readOnly;
                        };
                        command = [
                          (res.placeholder "SH")
                          "-c"
                          (lib.concatStringsSep " && " (
                            [
                              "id"
                              "echo uid_map $(cat /proc/self/uid_map)"
                              "echo HOME=$HOME"
                              "stat -c 'stat %n %u %g %a' ${lib.concatStringsSep " " paths}"
                              "/tmp/sh -c 'echo followed /tmp/sh'"
                            ]
                            ++ lib.optional (!readOnly) "touch /var/tmp/w $HOME/w && echo wrote"
                          ))
                        ];
                        volumeMounts = [
                          {
                            name = "data";
                            mountPath = "/data";
                          }
                        ];
                      }
                    ];
                    volumes = [
                      {
                        name = "data";
                        emptyDir = { };
                      }
                    ];
                  };
                };
              };
            };
        in
        pkgs.writeText "nixkube-probe-rootinit.json" (
          builtins.toJSON {
            inherit (good) resource;
            refusedResource = bad.resource;
            jobs = {
              userns = job good "userns" { hostUsers = false; };
              host = job good "host" { hostUsers = true; };
              readonly = job good "readonly" {
                hostUsers = false;
                readOnly = true;
              };
              registry = job good "registry" {
                hostUsers = false;
                registryHost = "localhost";
              };
              registry-v6 = job good "registry-v6" {
                hostUsers = false;
                registryHost = "[::1]";
              };
            };
            refused = job bad "refused" { hostUsers = true; };
            # Never created: the registry answers 404 for it.
            missing = job (resource "probe-rootinit-missing" [ ]) "missing" {
              hostUsers = false;
              registryHost = "127.0.0.1";
            };
          }
        );
      rollout = pkgs.writeText "nixkube-probe-storepaths-rollout.json" (
        builtins.toJSON {
          a = {
            inherit (a) resource;
            deployment = deployment a;
          };
          b = {
            inherit (b) resource;
            deployment = deployment b;
          };
        }
      );
    };
}
