# How nixkube works

A container needs programs. With nixkube, they come from a Nix store on the node
and not from the image. You name a store path in the pod, and nixkube puts it,
with everything that it needs, at `/nix` in the container. These pages explain
how. This one has the words and the map. You do not need to know Nix.

```{toctree}
:maxdepth: 1

csi-volume
nri-container
cluster
node-builder
trust
```

## The words

About Nix:

- **Store path**: a directory or a file such as `/nix/store/…-hello-2.12`. It
  holds one package, and its content never changes.
- **Closure**: a store path together with every store path that it needs to run.
- **Nix store**: the directory with the store paths. Each node has one for all
  its pods.
- **System**: the processor and the operating system of a node, such as
  `x86_64-linux`.
- **Nix expression**: a program that says how to build a package. To *evaluate* it
  is to run it. A **flake reference** is the address of a repository with such
  programs.
- **Sandbox**: the closed room in which a build runs. The build sees its inputs
  and not the rest of the machine.
- **Cache**: a server with store paths that are already built. Nix downloads a
  path from a cache when it can, and builds it when it must.
- **Signature**: the proof that the owner of a key made or checked a store path.
  A store refuses a path from a cache when it trusts no signature on it. A path
  whose name comes from its own content needs no signature.
- **Garbage collector (GC)**: the program that deletes store paths that nobody
  uses. A **GC root** is a link that says "keep this path and its closure".

About Kubernetes:

- **Kubelet**: the Kubernetes program on each node that starts pods.
- **Container runtime**: the program that the kubelet uses to start containers,
  such as containerd or CRI-O.
- **CSI**: the interface through which the kubelet asks another program, the
  driver, for a volume.
- **NRI**: the interface through which the container runtime asks a plugin about
  each container before it creates it.

About nixkube:

- **Node pod**: nixkube's own pod on each node. It holds the CSI driver, the NRI
  plugin and a **store server**, the program that adds paths to the node's store.
- **pynixd**: the cluster's own cache and build server. Some pages and options
  call it *central*. nixkube can run without it.
- **Builder pod** and **build pod**: a builder pod stays and takes many builds. A
  build pod runs one build and ends. A **node builder** is a builder pod that runs on
  every node.
- **Bundle**, or `NixKubeBundle`: an object in the cluster that lists the store
  paths of a container for each system. A pod names the bundle and not the paths.

## The map

```{graphviz} map.dot
```

Solid arrows are requests, and dashed arrows show where files come from. You can
leave out the boxes with a dashed border.

1. **You bring the store paths.** You or your CI push them to the cluster's
   pynixd or to another cache that the nodes use. You can also ask pynixd to build
   them, in the cluster or on a machine that you add. The nodes take what pynixd
   built only after you turn on its signatures:
   [The parts in the cluster](cluster.md) shows the settings.
2. **Something asks for a pod's files.** Which one depends on how you wrote the
   pod. For a volume, the kubelet asks the CSI driver. For a store path in the
   command or in an annotation, the container runtime asks the NRI plugin.
3. **The store server gets the paths** that the node does not have. It asks the
   cluster's pynixd first, and the public caches next.
4. **The node pod mounts the closure** in your pod. Your pod sees its own closure
   and not the rest of the node's store.

## Which page to read

| Question | Page |
| --- | --- |
| What happens when a pod has a nixkube volume? | [A pod starts with a CSI volume](csi-volume.md) |
| What happens when a container names a store path and has no volume? | [A container starts with NRI](nri-container.md) |
| How does a node start, where do paths come from, who builds, who deletes? | [The parts in the cluster](cluster.md) |
| Who can use nixkube, what can it do on a node, and which paths does it accept? | [What nixkube trusts](trust.md) |
| How can builds share a node with my pods? | [A build runs on a node builder](node-builder.md) |
| How does a pod see only its own paths? | [How a pod sees the store](../store-presentation.md) |
| What does pynixd do with a build? | [pynixd's architecture pages](https://nixidae.org/pynixd/architecture/index.html) |

## The smallest installation

nixkube needs one thing on each node, the node pod. This is the smallest
configuration:

```nix
{
  nixkube.enable = true;
  nixkube.hostSystem = "x86_64-linux"; # the machine where you run ekn
  nixkube.pynixd.enable = false;
}
```

`ekn` is the program that makes the Kubernetes manifest from these options. You get
the node pods, a job that makes the keys, and the small controller for
[bundles](../bundles.md). There is no cache in the cluster, so
each store path must be in a public cache, or in one that you add to
`nixkube.nixConfig.settings`.

The rest is optional:

| Part | Option | Default | What it adds |
| --- | --- | --- | --- |
| The cluster's pynixd, with builder pods | `nixkube.pynixd.enable` | on | A cache near the nodes, and builds. It needs `nixkube.buildPods.enable`. |
| The permission for a build to make its sandbox (a seccomp profile) | `nixkube.buildPods.enable` | off | What a builder pod and a build pod need on a node. |
| [Build pods](../build-pods.md) | `nixkube.buildPods.builds` | on, with the option above | One pod for each build. |
| [A builder on every node](../node-builders.md) | `nixkube.nodeBuilders.enable` | off | Builds that start at once. It needs build pods. |
| The host's store in place of an own one | `nixkube.hostStore.enable` | off | Less disk on NixOS nodes. |
| [Updates of NixOS nodes](../guides/nixos-rollout.md) | `nixkube.nixosHost.enable` | off | The *NixOS controller*, which switches the nodes to a new NixOS configuration. |

So `nixkube.enable` alone is an error: turn on `nixkube.buildPods.enable`, or turn
off `nixkube.pynixd.enable`. The CSI driver and the NRI plugin are always both on.
[Getting started](../getting-started.md) has an installation with pynixd.
