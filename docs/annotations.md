# Annotations and attributes

A test in nixkube fails when an annotation, a volume attribute or a node label
of the node program is not on this page. It does not check the `nixkube/TARGET` names,
nor what pynixd writes.

## Annotations of a pod

`TARGET` is `pod` for every container, or the name of one container. A container
gets the store paths of both. For `-rw`, for `-exclude` and for one `PATH`, the
value for the container wins. A suffix after the target, such as
`nixkube/pod-1`, gives several annotations for one target. Any text after the `-`
is a suffix, so `nixkube/app-sidecar` also applies to the container `app`
(nixidae/nixidae#2104).

| Annotation | Value, and what it does |
| --- | --- |
| `nixkube/TARGET` | Store paths. NRI mounts them at `/nix`. |
| `nixkube/TARGET` | `PATH=SOURCE`. NRI also mounts `SOURCE` read-only at `PATH`. `SOURCE` is a store path, a file or directory in one, a path under `/nix/var/result`, or `/nix/store`: the store of the container itself. `PATH` is absolute. Neither can have `..` in it. |
| `nixkube/TARGET-rw` | `"true"`. The container can write to `/nix`. |
| `nixkube/TARGET-exclude` | `"true"`. NRI does nothing to the container. With `pod`, a CSI volume has only its own package. |
| `nixkube.nixidae.org/result` | JSON: `{container: {system: store path}}`. NRI links the path for the node's system at `/nix/var/result`. |
| `nixkube.nixidae.org/paths` | The name of a [NixKubeBundle](bundles.md), or JSON: `{container: name}`. NRI gives the container the paths of the bundle. |
| `nixkube.nixidae.org/store-volume` | The name of an `emptyDir` volume of the pod. All containers share one writable `/nix` on that volume. The store has the paths of `nixkube/pod`. |
| `nixkube.nixidae.org/store-volume.CONTAINER` | The name of an `emptyDir` volume. The same, for one container. |
| `nixkube.nixidae.org/store.CONTAINER` | Store paths. The paths of that container's store, in place of `nixkube/pod`. |
| `nixkube.nixidae.org/sees.CONTAINER` | `OTHER:PATH`. The container also gets the store of the container `OTHER` at `PATH`, and can write to it. Each of the two needs a store: `OTHER` its own `store-volume.OTHER`. |
| `nixkube.nixidae.org/store-requests` | The name of a container. That container can [ask nixkube for more store paths while it runs](guides/nri.md), with `nixkube-store-request`. It needs a `store-volume`, and a namespace that matches a pattern in `nixkube.nri.storeRequests.namespaces`. |

`nixkube/discard: "true"` is for the configuration, not the cluster. A render then
does not build the paths that the object names, as long as
`nixkube.discardStringContext` is on. It still builds the check of the settings
(`nixkube.checkPynixdSettings`), which needs pynixd for the machine that renders.

`nixkube.nixidae.org/delegate-cgroup` names one container of a pod in nixkube's
own namespace. That container can make cgroups below its own, with no privilege. It
also reads the memory limit and use of all pods of its node, in `/run/nixkube/kubepods`.
It can write no file of the node.
[The builder on every node](node-builders.md) uses it. Its pod mounts a `/nix` of its own, or
[the one of the host](node-builders.md#the-store-of-the-host).

`nixkube.nixidae.org/node-memory` names another container of such a pod. That container reads the
same files, and can write `memory.reclaim` beside them, which frees memory of all pods. It can also
write files of the whole node, in `/run/nixkube/node`: `vm.swappiness`, the switch of the
multi-generational LRU, and one of at most 64 KiB that keeps the node's own values. It cannot be
the container that `delegate-cgroup` names. The pod must not have a user namespace of its own.

## Attributes of a volume

| Attribute | Value |
| --- | --- |
| `x86_64-linux`, `aarch64-linux` | The store path for a node of that system. |
| `flakeRef` | A flake reference, which the node builds. |
| `nixExpr` | A Nix expression, which the node builds. It can use [only some sources](guides/csi.md#what-an-expression-can-use). |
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
| `nixkube/host-builder` | `true` when the host's Nix and the node builder have the same `start-id`, so that no two builds get the same user ids. |
| `nixkube/userns` | `true` when a build pod can make Nix's sandbox. The annotation `nixkube/userns-error` has the reason when it cannot. |
| `nixkube/nri-store` | `true` when NRI on the node serves `store-volume`. |
| `nixkube/build-runner` | `true` on each node where nixkube's NRI plugin runs. |
| `nixkube/probed` | `true` after pynixd ran a test build on the node, for its builder pods. |

pynixd also writes two annotations on a node:

| Annotation | Meaning |
| --- | --- |
| `nixkube.nixidae.org/builds` | On a cordoned node with a node builder: [how many builds still run there](node-builders.md#restart-or-remove-a-node). |
| `nixkube/features` | The features that the test build found, with commas between them. |

You can set these labels on a Node:

| Label | Meaning |
| --- | --- |
| `nixkube.nixidae.org/reserved: "true"` | No build pod starts on the node, and its node builder gets only builds that [ask for this node](node-builders.md#try-a-new-node-first). |
| `nixkube.nixidae.org/max-builds: "2"` | The node builder runs no more builds than this at once. [Fewer builds on one node](node-builders.md#fewer-builds-on-one-node). |

## Labels of the cluster's keys

`nixkube.nixidae.org/keys: init` is on `Secret/ssh-key`, `ConfigMap/ssh-dynauth` and
`Secret/nix-key`. The job `init` sets it on the keys that it makes, and refuses to
use keys without it: see [The job `init` fails](guides/troubleshooting.md).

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
