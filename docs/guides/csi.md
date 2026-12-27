# Mount a store with a CSI volume

The pod declares a volume with the driver `nixkube`, and each container mounts
it at `/nix`:

```{literalinclude} csi.nix
:language: nix
```

- **`subPath = "nix"`** is necessary. The volume has the store in its `nix`
  directory. nixkube writes the event `NixMissingSubPath` on a pod without it.
- **`readOnly = true`** mounts the store read-only. The default is `false`: the
  container can write to `/nix`, and the changes go away with the pod.
- The volume also has each store path that the pod object names, such as in
  the command, the environment or an annotation. A volume with no attributes
  is enough for such a pod.
- The package of the volume is at `/nix/var/result`. The scratch image has
  `/nix/var/result/bin` in its `PATH`, so the command is only `hello`.

## Name the package

nixkube uses the first of these attributes that the volume has:

| Attribute | Value |
| --- | --- |
| `x86_64-linux`, `aarch64-linux` | A store path for nodes of that system. |
| `flakeRef` | A flake reference, such as `github:nixos/nixpkgs/nixos-unstable#hello`. [It has limits](#what-a-flake-can-use). |
| `nixExpr` | A Nix expression that gives a derivation. [It has limits](#what-an-expression-can-use). |

nixkube evaluates `flakeRef` and `nixExpr` when the pod starts. That can take
minutes, and the result can change between two starts. Use a store path where
you can. When the build fails, nixkube does not try the next attribute. A store
path cannot begin with `-`.

The same volume as YAML:

```yaml
volumes:
  - name: nix
    csi:
      driver: nixkube
      readOnly: true
      volumeAttributes:
        flakeRef: github:nixos/nixpkgs/nixos-unstable#hello
```

## What an expression can use

A `nixExpr` can download from GitHub, GitLab and SourceHut, with `fetchTree`:

```yaml
volumeAttributes:
  nixExpr: |
    let
      nixpkgs = builtins.fetchTree {
        type = "github";
        owner = "NixOS";
        repo = "nixpkgs";
        rev = "7dd199b0e2993e37b4775ed66b1c291699608c9f";
      };
    in
    (import nixpkgs { }).hello
```

It cannot use these:

- **Any other address.** `fetchTarball "https://..."` is refused, also for GitHub.
- **A file of the node.** `builtins.readFile "/etc/hostname"` is refused.
- **An environment variable.** `builtins.getEnv` gives an empty string.
- **`<nixpkgs>`.** The node has no search path for Nix.

The limits are for the evaluation. The expression can still build a package that
downloads its source with `pkgs.fetchurl`.

## What a flake can use

A `flakeRef` begins with `github:`, `gitlab:` or `sourcehut:`, or is a name of the
flake registry, such as `nixpkgs#hello`. Each input of the flake, and each input of
those, comes from GitHub, GitLab or SourceHut too.

These are refused:

- **A directory or an archive of the node**, such as `path:/srv/app` and
  `git+file:///srv/app`.
- **Any other address**, such as `https://...` and `git+https://...`, also as an input.

The build of the flake can still download its sources with `pkgs.fetchurl`. For a flake
from somewhere else, build it in CI and give the pod the store path.

## One mount for each path

`presentation: farm` gives the volume as one read-only mount for each store
path. Mount such a volume at `/nix` with **no** `subPath`, and with
`readOnly: true`. Most pods do not need it.
[How a pod sees the store](../store-presentation.md) compares the ways.

[Annotations and attributes](../annotations.md) lists every attribute.
