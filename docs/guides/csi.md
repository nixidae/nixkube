# Mount a store with a CSI volume

The pod declares a volume with the driver `nixkube`, and each container mounts
it at `/nix`:

```{literalinclude} csi.nix
:language: nix
```

- **`subPath = "nix"`** is necessary. The volume has the store in its `nix`
  directory. nixkube writes the event `NixMissingSubPath` on a pod without it.
- **`readOnly = true`** mounts the store read-only. Without it, the container
  can write to `/nix`, and the changes go away with the pod.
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
| `flakeRef` | A flake reference, such as `github:nixos/nixpkgs/nixos-unstable#hello`. |
| `nixExpr` | A Nix expression that gives a derivation. |

nixkube evaluates `flakeRef` and `nixExpr` when the pod starts. That can take
minutes, and the result can change between two starts. Use a store path where
you can. When the build fails, nixkube does not try the next attribute. A store
path or a flake reference cannot begin with `-`.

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

## One mount for each path

`presentation: farm` gives the volume as one read-only mount for each store
path. Mount such a volume at `/nix` with **no** `subPath`, and with
`readOnly: true`. Most pods do not need it.
[How a pod sees the store](../store-presentation.md) compares the ways.

[Annotations and attributes](../annotations.md) lists every attribute.
