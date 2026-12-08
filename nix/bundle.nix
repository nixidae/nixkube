# SPDX-License-Identifier: Apache-2.0

/**
  A NixKubeBundle named by the hash of its spec, and the annotation a
  pod names it with (RFC-009 Proposal 6, a prototype; `kubenix/bundle.nix`).
  Modules reach it as the module argument `nixkubeLib.bundle`.

  A change to any path changes the name, so the pod template changes with it
  and the workload rolls. nixkube's NixKubeBundle controller makes each
  ReplicaSet, ControllerRevision, Job, CronJob and bare Pod that names the
  resource one of its owners, so the old resource stays while a rollback can
  still need it, and the deploy does not prune it.

  One spec has two outputs. The driver: a pod names the resource, and nixkube
  mounts the store paths. An OCI image: `images`, one per system, for a
  runtime without nixkube (nixidae/nixidae#1883).

  # Inputs

  `name`
  : The resource's name, before the hash.

  `namespace`
  : The pods' namespace.

  `systems`
  : `{ <system> = { <KEY> = <path in the store>; }; }`. The key `result` is
    linked at /nix/var/result.

  `init`
  : Optional. `{ <system> = { mustExist; dirs; copies; links; }; }`, the root
    init NRI applies to each container that takes the resource (RFC-009
    Proposal 7). dinix's `rootInit` module renders it.

  `config`
  : Optional. What the container runs, as the OCI image config holds it:
    `{ entrypoint ? [ ]; cmd ? [ ]; env ? { }; user ? { uid; gid; }; workingDir ? ""; }`.
    A string may hold `placeholder KEY`, which becomes each system's own path.
    `env` is a map; an image without `PATH` in it gets
    `PATH=/nix/var/result/bin` when the key `result` is there.

  # Output

  `{ name, resource, annotations, placeholder, container, ociConfig, images }`:

  - `placeholder KEY`: the text NRI replaces in a container's argv and env.
  - `container`: the pod container fields `config` gives (`command`, `args`,
    `env`, `workingDir`, `securityContext.runAsUser`/`runAsGroup`), with
    placeholders, for a pod on the driver.
  - `ociConfig system`: the image config for one system, placeholders
    replaced.
  - `images pkgs`: `{ <system> = <nix2container image>; }`, built with
    *pkgs*. Each has nix2container's `copyTo`, `copyToRegistry` and
    `copyToPodman`.
  - `push pkgs repository`: a script that pushes every system's image and
    the index over them, `<repository>:<hash>`, and prints that name.
*/
{
  lib,
  # nix2container, for `images`. The rest of the output needs nothing.
  sources ? null,
}:
{
  name,
  namespace,
  systems,
  init ? { },
  config ? { },
}:
let
  group = "nixkube.nixidae.org";
  placeholder = key: "${group}/${key}";

  configKeys = [
    "entrypoint"
    "cmd"
    "env"
    "user"
    "workingDir"
  ];
  unknownConfig = lib.subtractLists configKeys (lib.attrNames config);
  cfg = {
    entrypoint = [ ];
    cmd = [ ];
    env = { };
    user = null;
    workingDir = "";
  }
  // config;

  spec = {
    systems = lib.mapAttrs (_: lib.mapAttrs (_: toString)) systems;
  }
  // lib.optionalAttrs (init != { }) { inherit init; }
  // lib.optionalAttrs (config != { }) { inherit config; };
  hash = builtins.substring 0 10 (
    builtins.hashString "sha256" (builtins.unsafeDiscardStringContext (builtins.toJSON spec))
  );
  fullName = "${name}-${hash}";

  goarch = {
    x86_64-linux = "amd64";
    aarch64-linux = "arm64";
  };

  # Longest key first: `KEY` must not take the front of `KEY_2`.
  resolve =
    system:
    let
      values = spec.systems.${system};
      keys = lib.sort (a: b: lib.stringLength a > lib.stringLength b) (lib.attrNames values);
    in
    lib.replaceStrings (map placeholder keys) (map (key: values.${key}) keys);

  ociConfig =
    system:
    let
      r = resolve system;
      env = lib.mapAttrs (_: r) cfg.env;
      path = lib.optionalAttrs (!(env ? PATH) && spec.systems.${system} ? result) {
        PATH = "/nix/var/result/bin";
      };
    in
    lib.filterAttrs (_: v: v != [ ] && v != "" && v != null) {
      Entrypoint = map r cfg.entrypoint;
      Cmd = map r cfg.cmd;
      Env = lib.mapAttrsToList (k: v: "${k}=${v}") (path // env);
      User = if cfg.user == null then "" else "${toString cfg.user.uid}:${toString cfg.user.gid}";
      WorkingDir = r cfg.workingDir;
    };

  /*
    The root filesystem one system's image starts from: scratch's mount
    points, /nix/var/result, then the init as NRI applies it (dirs, copies,
    links; mustExist checked last). Ownership and modes are not in the store;
    `rootPerms` sets them in the layer.
  */
  root =
    pkgs: system:
    let
      sysInit = init.${system} or { };
      values = spec.systems.${system};
      q = lib.escapeShellArg;
      dirs = lib.attrNames (sysInit.dirs or { });
    in
    pkgs.runCommand "${fullName}-root-${system}" { } ''
      mkdir -p $out/{proc,sys,dev,etc,run,tmp} $out/nix/var/nixkube
      ${lib.optionalString (values ? result) "ln -s ${q values.result} $out/nix/var/result"}
      # Every path the bundle names, so the image holds the keys no config names.
      printf '%s' ${q (builtins.toJSON values)} > $out/nix/var/nixkube/values.json
      ${lib.concatMapStrings (p: "mkdir -p $out${q p}\n") (lib.sort lib.lessThan dirs)}
      ${lib.concatStrings (
        lib.mapAttrsToList (p: c: ''
          mkdir -p "$(dirname $out${q p})"
          cp --no-preserve=mode ${q c.source} $out${q p}
        '') (sysInit.copies or { })
      )}
      ${lib.concatStrings (
        lib.mapAttrsToList (p: target: ''
          mkdir -p "$(dirname $out${q p})"
          ln -s ${q target} $out${q p}
        '') (sysInit.links or { })
      )}
      ${lib.concatStrings (
        lib.mapAttrsToList (
          p: m:
          let
            kind = m.kind or "any";
            test =
              {
                any = "-e";
                dir = "-d";
                file = "-f";
              }
              .${kind};
          in
          ''
            [ ${test} $out${q p} ] || { echo "mustExist: ${p} is not a ${kind} in the image" >&2; exit 1; }
          ''
        ) (sysInit.mustExist or { })
      )}
    '';

  rootPerms =
    rootDrv: system:
    let
      sysInit = init.${system} or { };
      at = p: "^${lib.escapeRegex "${rootDrv}${p}"}$";
      entry =
        p: e:
        {
          path = rootDrv;
          regex = at p;
        }
        // lib.optionalAttrs (e ? mode) { inherit (e) mode; }
        // lib.optionalAttrs (e ? uid) { inherit (e) uid; }
        // lib.optionalAttrs (e ? gid) { inherit (e) gid; };
    in
    [
      # The store's modes are read-only; an image's root is its owner's to write.
      # First: every entry that matches sets uid and gid again.
      {
        path = rootDrv;
        regex = "^${lib.escapeRegex "${rootDrv}"}(/.*)?$";
        orMode = "0200";
      }
      {
        path = rootDrv;
        regex = at "/tmp";
        mode = "1777";
      }
    ]
    ++ lib.mapAttrsToList entry (sysInit.dirs or { })
    ++ lib.mapAttrsToList entry (sysInit.copies or { });

  nix2container =
    pkgs:
    if sources == null then
      throw "nixkubeLib.bundle: `images` and `push` need nix2container; import nix/bundle.nix with `sources`"
    else
      import sources.nix2container { inherit pkgs; };

  /*
    One image per system to `<repository>:<hash>-<arch>`, then the index over
    them to `<repository>:<hash>`. skopeo's `nix:` transport sends the
    store paths the image names, with no tarball between. The index is
    crane's, as scratch's is (`scratchimage.nix`). Credentials: whatever
    skopeo and crane find, e.g. after `crane auth login`.
  */
  push =
    pkgs: repository:
    let
      built = images pkgs;
      archOf = system: goarch.${system};
      tagOf = system: "${repository}:${hash}-${archOf system}";
    in
    pkgs.writeShellApplication {
      name = "push-${fullName}";
      runtimeInputs = [
        (nix2container pkgs).skopeo-nix2container
        pkgs.crane
      ];
      # `--insecure`: a registry on plain HTTP or with a certificate nothing trusts.
      text = ''
        skopeo_tls=()
        crane_tls=()
        if [ "''${1:-}" = --insecure ]; then
          skopeo_tls=(--dest-tls-verify=false)
          crane_tls=(--insecure)
        fi
        ${lib.concatStrings (
          lib.mapAttrsToList (system: image: ''
            skopeo copy "''${skopeo_tls[@]}" nix:${image} docker://${tagOf system} >&2
          '') built
        )}
        crane index append "''${crane_tls[@]}" ${
          lib.concatMapStringsSep " " (system: "--manifest ${tagOf system}") (lib.attrNames built)
        } --tag ${repository}:${hash}
        echo ${repository}:${hash}
      '';
    };

  images =
    pkgs:
    let
      n2c = (nix2container pkgs).nix2container;
    in
    lib.mapAttrs (
      system: _:
      let
        rootDrv = root pkgs system;
      in
      n2c.buildImage {
        name = fullName;
        arch = goarch.${system} or (throw "nixkubeLib.bundle: no OCI architecture for ${system}");
        copyToRoot = [ rootDrv ];
        perms = rootPerms rootDrv system;
        config = ociConfig system;
      }
    ) spec.systems;
in
assert lib.assertMsg (unknownConfig == [ ])
  "nixkubeLib.bundle: config has ${lib.concatStringsSep ", " unknownConfig}; it takes ${lib.concatStringsSep ", " configKeys}";
{
  name = fullName;
  resource = {
    apiVersion = "${group}/v1alpha1";
    kind = "NixKubeBundle";
    metadata = {
      name = fullName;
      inherit namespace;
    };
    inherit spec;
  };
  annotations."${group}/paths" = fullName;
  inherit
    placeholder
    ociConfig
    images
    push
    ;
  container =
    lib.optionalAttrs (cfg.entrypoint != [ ]) { command = cfg.entrypoint; }
    // lib.optionalAttrs (cfg.cmd != [ ]) { args = cfg.cmd; }
    // lib.optionalAttrs (cfg.env != { }) {
      env = lib.mapAttrsToList (name: value: { inherit name value; }) cfg.env;
    }
    // lib.optionalAttrs (cfg.workingDir != "") {
      # NRI replaces placeholders in argv and env only.
      workingDir =
        if lib.hasInfix "${group}/" cfg.workingDir then
          throw "nixkubeLib.bundle: workingDir ${cfg.workingDir} names a placeholder, which a pod on the driver cannot take"
        else
          cfg.workingDir;
    }
    // lib.optionalAttrs (cfg.user != null) {
      securityContext = {
        runAsUser = cfg.user.uid;
        runAsGroup = cfg.user.gid;
      };
    };
}
