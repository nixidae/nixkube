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
  # system's entries are paths no store holds. `owned`: NRI adds the pod to
  # the resource's owners, and the garbage collector deletes the resource
  # with the Job's pods.
  storePaths = lib.genAttrs [ "hashed" "owned" ] (
    variant:
    let
      other = if system == "x86_64-linux" then "aarch64-linux" else "x86_64-linux";
      missing = "/nix/store/00000000000000000000000000000000-not-on-this-node";
      paths = import ../storepaths.nix { inherit lib; } {
        name = "probe-${variant}";
        namespace = "nixkube";
        ownedByPods = variant == "owned";
        systems = {
          ${system} = {
            SH = "${pkgs.busybox}/bin/sh";
            HELLO = lib.getExe pkgs.hello;
            result = pkgs.hello;
          };
          ${other} = {
            SH = "${missing}/bin/sh";
            HELLO = "${missing}/bin/hello";
            result = missing;
          };
        };
      };
    in
    pkgs.writeText "nixkube-probe-storepaths-${variant}.json" (
      builtins.toJSON {
        inherit (paths) resource;
        job = {
          apiVersion = "batch/v1";
          kind = "Job";
          metadata = {
            generateName = "probe-storepaths-${variant}-";
            namespace = "nixkube";
            labels."app.kubernetes.io/component" = "uml-probe";
          };
          spec = {
            backoffLimit = 0;
            template = {
              metadata = { inherit (paths) annotations; };
              spec = {
                restartPolicy = "Never";
                containers = [
                  {
                    name = "storepaths";
                    image = scratch;
                    imagePullPolicy = "Never";
                    env = [
                      {
                        name = "HELLO";
                        value = paths.placeholder "HELLO";
                      }
                    ];
                    command = [
                      (paths.placeholder "SH")
                      "-c"
                      "$(HELLO) && \"$HELLO\" && /nix/var/result/bin/hello"
                    ];
                  }
                ];
              };
            };
          };
        };
      }
    )
  );
}
