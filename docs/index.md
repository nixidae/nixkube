# nixkube

A Nix store in Kubernetes pods. Through CSI and NRI, nixkube makes store paths,
flake references and Nix expressions into pod volumes. Each volume lives as
long as its pod.

New to Nix, CSI or NRI? [How nixkube works](architecture/index.md) follows a pod
from the API server to a running container.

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
guides/gc-roots
guides/troubleshooting
build-pods
node-builders
guides/high-availability
preview-rendering
```

```{toctree}
:maxdepth: 1
:caption: Reference

annotations
options
logging
compatibility
changelog
```

```{toctree}
:maxdepth: 1
:caption: Explanation

architecture/index
store-presentation
node-store
```
