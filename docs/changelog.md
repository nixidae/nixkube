# Changelog

What changes for a person who runs nixkube.

## Not released

- `nixkube.cache` is `nixkube.pynixd`. The old name works, with a warning.
- `nixkube.pynixd.builder.daemon` is gone. A builder runs no Nix daemon, and
  needs `nixkube.buildPods.enable` for its sandbox.
- `nixkube.node.storeServer = "pynixd"` is refused. Use `pynixd-daemonless` or
  `nix-daemon`.

## 0.5.0, 2026-03-06

- New: [NRI](guides/nri.md). An annotation or a store path in the command gives
  a container its store, with no volume.
- New: `nixkube.systems` chooses the architectures.
- The project's name is nixkube. It was nix-csi. To update:
  - **Options:** `nix-csi` is `nixkube`. The old name works, with a warning.
  - **Namespace:** the default is `nixkube`, not `nix-csi`.
  - **CSI driver:** the name is `nixkube`. `nixkube.node.compat` keeps the old
    name `nix.csi.store` too, and it is on by default.
  - **Annotations:** `nix-csi/...` is `nixkube/...`.
- A read-only CSI volume is read-only. Before, a container could write to it.
- Paths are signed before a node copies them to the cache.
