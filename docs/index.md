# nixkube

A Nix store in Kubernetes pods. Through CSI and NRI, nixkube makes store paths,
flake references and Nix expressions into pod volumes. Each volume lives as
long as its pod.

```{toctree}
:maxdepth: 1
:caption: Start

getting-started
```

```{toctree}
:maxdepth: 1
:caption: Guides

guides/pod-store
guides/csi
guides/nri
bundles
guides/nixos-rollout
guides/troubleshooting
build-pods
preview-rendering
```

```{toctree}
:maxdepth: 1
:caption: Reference

annotations
options
compatibility
changelog
```

```{toctree}
:maxdepth: 1
:caption: Explanation

store-presentation
node-store
```
