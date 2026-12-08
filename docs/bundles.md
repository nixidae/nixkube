# NixKubeBundle

A NixKubeBundle (short name `nkb`) names what a container runs: store paths
for each system, the root init, and the image config. One spec has two
outputs:

- **The driver.** A pod names the bundle, and nixkube mounts the store paths
  into it. No image is built or pushed.
- **An OCI image.** The same spec builds one image per system, and an index
  over them, for a runtime without nixkube.

`nixkubeLib.bundle` (`nix/bundle.nix`) makes both from one call.

## The spec

```nix
b = nixkubeLib.bundle {
  name = "hello";
  namespace = "apps";
  systems.x86_64-linux = {
    result = pkgs.hello;                 # linked at /nix/var/result
    HELLO = lib.getExe pkgs.hello;
    SH = "${pkgs.busybox}/bin/sh";
  };
  init.x86_64-linux = {                  # dinix's rootInit renders this
    dirs."/home/app" = { mode = "0750"; uid = 1000; gid = 1000; };
    copies."/etc/passwd" = { source = passwd; mode = "0644"; };
    links."/bin/sh" = "${pkgs.busybox}/bin/sh";
  };
  config = {
    entrypoint = [ (b.placeholder "SH") "-c" ];
    cmd = [ "$GREETER --greeting=hi" ];
    env.GREETER = b.placeholder "HELLO";
    user = { uid = 1000; gid = 1000; };
    workingDir = "/home/app";
  };
};
```

`b.placeholder KEY` is the text `nixkube.nixidae.org/KEY`. A pod keeps it,
and NRI replaces it with the node's own path. An image gets each system's
path at build time.

`config` holds the OCI image config's `Entrypoint`, `Cmd`, `Env`, `User` and
`WorkingDir`. `env` is a map. An image without `PATH` in `env` gets
`PATH=/nix/var/result/bin` when the key `result` is there, as scratch does.

## On the driver

`b.resource` is the object to render, and `b.annotations` or the image
`localhost:<port>/nkb/<namespace>/<name>` names it in a pod.
`b.container` holds the pod fields `config` gives: `command`, `args`, `env`,
`workingDir` and `securityContext.runAsUser`/`runAsGroup`. Merge it into
the container.

NRI can replace placeholders in argv and env, and nothing else: an NRI
adjustment cannot set a container's user or working directory. That is why
the pod spec carries them, and why `workingDir` with a placeholder is
refused for the driver.

## As an image

`b.images pkgs` is `{ <system> = <image>; }`, built with nix2container.
Each image has nix2container's `copyTo`, `copyToRegistry` and
`copyToPodman`:

```sh
nix run --file . myBundle.images.x86_64-linux.copyToPodman
```

The root filesystem is scratch's mount points, `/nix/var/result`, and the
init: dirs, copies, then links, with `mustExist` checked against the result.
Modes and owners go into the layer, not the store. `/tmp` is `1777`, and
every directory is writable by its owner.

`b.push pkgs repository` is a script that pushes each system's image as
`<repository>:<hash>-<arch>`, then the index over them as
`<repository>:<hash>`, and prints that name. `--insecure` is for a registry
on plain HTTP or with a certificate nothing trusts. It needs every system's
paths built, or a builder that can build them.

Measured on 2026-12-08, x86_64-linux: `hello` with a busybox entrypoint, a
`/etc/passwd` copy and a `/home/app` owned by 1000:1000. podman ran the
image as `uid=1000(app)` in `/home/app`. The pushed index, pulled from a
local registry, ran the same way.
