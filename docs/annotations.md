# Annotations and attributes

A test in nixkube fails when a name in the code is not on this page.

## Annotations of a pod

`TARGET` is `pod` for every container, or the name of one container. The value
for one container wins. A suffix after the target, such as `nixkube/pod-1`, gives
several annotations for one target.

| Annotation | Value, and what it does |
| --- | --- |
| `nixkube/TARGET` | Store paths. NRI mounts them at `/nix`. |
| `nixkube/TARGET` | `PATH=SOURCE`. NRI also mounts `SOURCE`, a path in the store, at `PATH`. |
| `nixkube/TARGET-rw` | `"true"`. The container can write to `/nix`. |
| `nixkube/TARGET-exclude` | `"true"`. NRI does nothing to the container. With `pod`, a CSI volume has only its own package. |
| `nixkube.nixidae.org/result` | JSON: `{container: {system: store path}}`. NRI links the path for the node's system at `/nix/var/result`. |
| `nixkube.nixidae.org/paths` | The name of a [NixKubeBundle](bundles.md), or JSON: `{container: name}`. NRI gives the container the paths of the bundle. |
| `nixkube.nixidae.org/store-volume` | The name of an `emptyDir` volume of the pod. All containers share one writable `/nix` on that volume. The store has the paths of `nixkube/pod`. |
| `nixkube.nixidae.org/store-volume.CONTAINER` | The name of an `emptyDir` volume. The same, for one container. |
| `nixkube.nixidae.org/store.CONTAINER` | Store paths. The paths of that container's store, in place of `nixkube/pod`. |
| `nixkube.nixidae.org/sees.CONTAINER` | `OTHER:PATH`. The container also gets the store of the container `OTHER` at `PATH`, and can write to it. |
| `nixkube.nixidae.org/store-requests` | The name of a container. That container can ask nixkube for more store paths while it runs, with `nixkube-store-request`. Only in the namespaces of `nixkube.nri.storeRequests.namespaces`. |

`nixkube/discard: "true"` is for the configuration, not the cluster: easykubenix
then does not build the paths that the object names.

## Attributes of a volume

| Attribute | Value |
| --- | --- |
| `x86_64-linux`, `aarch64-linux` | The store path for a node of that system. |
| `flakeRef` | A flake reference, which the node builds. |
| `nixExpr` | A Nix expression, which the node builds. |
| `bundleKey` | A key of the pod's [NixKubeBundle](bundles.md). Its store path is the package of the volume. |
| `presentation` | `farm`: [one mount for each store path](store-presentation.md). |
| `storeVolume` | The name of an `emptyDir` volume of the pod. With `presentation: farm`, new store paths go to that volume. |
| `runnerStore` | pynixd sets it for a build pod. |
| `traceparent` | The trace that the mount belongs to, in the W3C format. |

## Labels of a node

nixkube sets these labels.

| Label | Meaning |
| --- | --- |
| `nixkube/host` | `nixos` on a NixOS node that shares its own store with nixkube. |
| `nixkube/userns` | `true` when a build pod can make Nix's sandbox. The annotation `nixkube/userns-error` has the reason when it cannot. |
| `nixkube/nri-store` | `true` when NRI on the node serves `store-volume`. |
| `nixkube/build-runner` | `true` when NRI on the node can run a build. |

## For build pods

pynixd sets these annotations on a [build pod](build-pods.md). They can change
without notice.

| Annotation | Meaning |
| --- | --- |
| `nixkube.nixidae.org/build-sandbox` | The container that is the builder. |
| `nixkube.nixidae.org/build-network` | The builder keeps the network. |
| `nixkube.nixidae.org/build-shell` | The file for `/bin/sh`. |
| `nixkube.nixidae.org/build-farm` | The volume with the inputs. |
| `nixkube.nixidae.org/build-launcher` | The program that starts the builder. |
