# Changelog

What changes for a person who runs nixkube.

## Not released

- The old name nix-csi is gone from what you write:
  - **CSI driver:** write `driver: nixkube` for `nix.csi.store`, and replace each
    pod that uses the old name **before you update**. The kubelet cannot unmount a
    volume of a driver that is gone, so such a pod stays in `Terminating`.
  - **Options:** write `nixkube` for `nix-csi`. Delete each line that sets
    `nixkube.node.compat`, also to `false`.
  - **Release file:** `nixkube-deployment.yaml`, not `nix-csi-deployment.yaml`.
- New: a container can [ask for store paths while it runs](guides/nri.md). It is
  off until `nixkube.nri.storeRequests.namespaces` names a namespace.
- NRI leaves pods of confidential runtimes alone, such as Contrast and Kata with
  SEV-SNP or TDX. Before, such a pod failed. `nixkube.nri.excludeRuntimeHandlers`
  has the names of the runtimes.
- An annotation `PATH=SOURCE` takes only a source in the store or under
  `/nix/var/result`, and mounts it read-only. With another source, the container
  does not start.
- A CSI volume whose store path or `flakeRef` begins with `-` is refused.
- A `nixExpr` downloads only from GitHub, GitLab and SourceHut.
  `builtins.readFile` on a file of the node is refused, and `builtins.getEnv`
  gives an empty string. Write
  [`fetchTree`](guides/csi.md#what-an-expression-can-use) for
  `fetchTarball "https://..."`.
- A node runs at most 8 builds of a `flakeRef` or a `nixExpr` at the same time, and
  at most 8 builds of a composefs image. The others wait.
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
  - **Options:** `nix-csi` is `nixkube`. This version accepts the old name,
    with a warning.
  - **Namespace:** the default is `nixkube`, not `nix-csi`.
  - **CSI driver:** the name is `nixkube`. In this version,
    `nixkube.node.compat` keeps the old name `nix.csi.store` too, and it is on by
    default.
  - **Annotations:** `nix-csi/...` is `nixkube/...`.
- A read-only CSI volume is read-only. Before, a container could write to it.
- Paths are signed before a node copies them to the cache.
