# A builder on every node

With `nixkube.nodeBuilders.enable`, each node runs one builder pod that stays. A
build starts there at once. A [build pod](build-pods.md) starts for one build, and
costs seconds before that build begins. [Where Nix builds run in
Kubernetes](https://nixidae.org/pynixd/design/kubernetes-builds.html) compares the
two, with measurements.

```nix
{
  nixkube.buildPods.enable = true;
  nixkube.nodeBuilders.enable = true;
}
```

Build pods stay on. A build that does not fit on a node's builder goes to one.

## What runs on a node

| Pod | Priority | What it does |
| --- | --- | --- |
| `nixkube-node-builder` | -1 | It registers at pynixd's central and builds. |
| `nixkube-node-builder-room` | -3 | It does nothing. Its memory request is what the builds on this node hold. |

The builder has no privilege and no path of the host. nixkube's NRI plugin gives
it [its own cgroup to write](annotations.md), so it can limit its builds.

## Memory

- **Builds leave memory free.** `nixkube.nodeBuilders.memoryFloor` is the number of
  MiB that stay free on the node, 2048 by default. They also stay free below the
  limit that the kubelet sets for all pods, when it reserves memory for the system. pynixd moves one limit over all
  builds of the node, so that other pods keep this room. When builds take the rest,
  the kernel ends one build, and no other process. A build that ran alone first runs again there with fewer
  cores. Central tries the others again when a node has more room. A build that is too large for the node goes to a build pod.
- **Build pods come last.** With node builders on, a build pod gets only what no node builder can build
  (`nixkube.buildPods.lastResort`). A build waits for a busy node builder. In a pod it would take memory that your
  pods use but did not request. When your pods leave builds no memory on any node for 10 minutes, waiting builds get
  pods. Set the option to `false` while only some nodes have a node builder.
- **Build pods stay in their size.** With node builders on, the memory request of a build
  pod is also its limit (`nixkube.buildPods.limitMemory`). A build that reaches it starts
  again in a pod of twice the size. At `nixkube.buildPods.memoryBytes` it fails. Set that
  below the free memory of a node.
- **The scheduler sees the builds.** The builder changes the request of the second pod
  while its builds grow and shrink. So the scheduler puts no pod on memory that a
  build uses.
- **Your pods go first.** A pod without a priority class has priority 0. When it needs
  the room, the scheduler removes the second pod, not the builder. The builds then have less memory.

Do not give the builder the class `system-node-critical`. The kubelet never evicts
such a pod. It evicts other pods in its place, and the builds go on.

## Updates

When the DaemonSet changes, the new builder starts beside the old one. The old one
takes no new build, ends the builds that it has, and leaves. Until then the second pod
asks for what both hold. The old builder has
`nixkube.nodeBuilders.drainSeconds` for that, one hour by default. A build that needs
longer starts again somewhere else.

## Restart or remove a node

A cordoned node gets no new build, also not in its node builder. The builds that run
there go on. The same holds for a node that is not Ready, or that has a taint that
`nixkube.node.tolerations` does not tolerate. After an uncordon it gets builds again.

`kubectl drain --ignore-daemonsets` does not wait for a node builder: Kubernetes never
evicts the pod of a DaemonSet there. So pynixd writes on a cordoned node how many builds
still run in its builder. Wait for zero before you restart the node by hand:

```sh
kubectl drain NODE --ignore-daemonsets --delete-emptydir-data
kubectl wait node NODE --timeout=10m \
  --for=jsonpath='{.metadata.annotations.nixkube\.nixidae\.org/builds}'=0
```

- **A [`NixOSRollout`](guides/nixos-rollout.md) waits for you**, for at most
  `nixkube.nodeBuilders.nodeDrainSeconds`, 600 by default. Then it restarts the node.
- **An autoscaler evicts the builder.** The builder leaves when its builds are done, or
  after the same time.

A build that did not end in time starts again on another node. This counts as no failure.
When every node is cordoned, builds wait, and their clients read why. So a cordon in a
cluster with one node stops all builds.

## Limits

- The inputs of a build come from central to the pod's own store. The first build on a
  node waits for them, and later builds find them there. A new pod starts with an
  empty store.
- The store and the build directories are on the node's disk, in a CSI volume. Kubernetes does not count them
  as the pod's storage, and gives them no limit. The builder removes old paths when the disk is 80 % full, until it
  is 70 % full. These are `gc_high_watermark` and `stores.local.gc_target_usage` in `nixkube.nodeBuilders.settings`.
  A build that runs can still fill the disk. pynixd gives a node no new build with less than
  `ranking.min_free_bytes` free, 2 GiB by default, in `nixkube.pynixd.controller.settings`. That value is for each
  store, also pynixd's own. To keep more free on the nodes alone, set `min-free`, in bytes, in
  `nixkube.pynixd.builder.nixConfig.settings`: pynixd adds it for the builders. Keep it above the free space at which
  the kubelet evicts pods, 10 % of the disk by default, or 15 % where the images are on the same disk.
- `nixkube.nodeBuilders.maxJobs` is the most builds on one node, 16 by default. pynixd
  lowers it while the node is under pressure.
- The builder Jobs of `nixkube.pynixd.builder` are off, because this DaemonSet takes
  their place. Set `builder-max` in `nixkube.pynixd.controller.settings` to keep them.
