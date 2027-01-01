# A builder on every node

With `nixkube.nodeBuilders.enable`, each node that [can](#what-a-node-needs) runs one
builder pod that stays. A build starts there at once. A [build pod](build-pods.md) starts for one build, and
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

Right after an install, a build can fail because no builder has registered yet. Start it
again when `kubectl get pods --namespace nixkube` shows the builders as ready.

## What a node needs

- **The label `nixkube/userns` with the value `true`.** nixkube sets it where a build
  can make its sandbox. A node with `false` gets no node builder, and its annotation
  `nixkube/userns-error` says why. When only some nodes have a node builder, set
  `nixkube.buildPods.lastResort = false`.
- **No taint, or one that `nixkube.node.tolerations` tolerates.**
- **NRI in the container runtime, and cgroup v2.** Without them the builds have no common
  memory limit, and the log of the builder has `memory_floor_off`.
- **Kubernetes 1.33**, which can change the memory request of a pod that runs. On an older
  version the scheduler does not see the memory of the builds.
- **Linux 6.9**, to free page cache without swapping programs out. On an older kernel, the
  kernel chooses.

## What runs on a node

| Pod | Priority | What it does |
| --- | --- | --- |
| `nixkube-node-builder` | -1 | It registers at pynixd's central and builds. |
| `nixkube-node-builder-room` | -3 | It does nothing. Its memory request is what the builds on this node hold. |

The builder has no privilege and no volume from the host, unless it builds
[into the store of the host](#the-store-of-the-host). nixkube's NRI plugin gives
it [its own cgroup to write](annotations.md), so it can limit its builds. A second container of its pod,
`node-memory`, runs no build. It writes the files of the node that keep your programs out of swap.

## Memory

- **Builds leave memory free.** `nixkube.nodeBuilders.memoryFloor` is the number of
  MiB that stay free on the node, 2048 by default. They also stay free below the
  limit that the kubelet sets for all pods, when it reserves memory for the system. pynixd moves one limit over all
  builds of the node, so that other pods keep this room. When builds take the rest,
  the kernel ends one build, and no other process. A build that ran alone first runs again there with fewer
  cores. Central tries the others again when a node has more room. A build that is too large for the node goes to a build pod.
- **Builds do not push your programs to swap.** While builds run, `node-memory` changes two settings of the node:
  `vm.swappiness` is 1, and the multi-generational LRU is off. It writes your values back 30 seconds after the last build.
  [What happens when memory is short](architecture/node-builder.md) has the details. To leave the settings alone, set
  `nixkube.nodeBuilders.settings.stores.local.pressure.swap_hold = null`.
- **Build pods come last.** With node builders on, a build pod gets only what no node builder can build
  (`nixkube.buildPods.lastResort`). A build waits for a busy node builder. In a pod it would take memory that your
  pods use but did not request. When your pods leave builds no memory on any node for 10 minutes, waiting builds get
  pods. The same holds when nodes are short of disk, or when node builders send no figures. Set the option to `false` while only some nodes have a node builder.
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
cluster with one node stops all builds. A build that failed on every other builder does
not wait for the one on a cordoned node: the client gets the errors at once.

## Try a new node first

Keep ordinary builds away from a new node until your test builds passed there. Set the label before
the node gets its builder:

```sh
kubectl label node NODE nixkube.nixidae.org/reserved=true
```

A builder can register seconds after its node joins. To be sure, start the kubelet of the new node
with `--node-labels=nixkube.nixidae.org/reserved=true`. The node then has the label from the start.

The node's builder then gets only the builds that ask for the node. Every node builder offers the
feature `node-NODE`, with the name of its own node:

```nix
runCommand "try-node" { requiredSystemFeatures = [ "node-NODE" ]; } "uname -a > $out"
```

When the test builds pass, remove the label. Ordinary builds start there at once:

```sh
kubectl label node NODE nixkube.nixidae.org/reserved-
```

- The label counts at once, also on a node that builds already. Builds that run there go on.
- A build that only this node could take fails, and the error names the node.
- No [build pod](build-pods.md) starts on the node either.
- The feature also works with no label: use it to build something on one certain node.

## Fewer builds on one node

`nixkube.nodeBuilders.maxJobs` is the same for every node. A label lowers it on one node:

```sh
kubectl label node NODE nixkube.nixidae.org/max-builds=2
```

- The label counts at once. Builds that run there go on, and no new one starts until the node is below the number.
- It counts all builds of the node's builder, the small ones too. With 1, a long build holds up each other build that
  waits for this node. Take 2 or more if the node can spare it.
- It only lowers. A number above `maxJobs` changes nothing.
- A value that is no whole number from 1 up counts as 1, and central logs `node_build_limit_invalid`.
- [Build pods](build-pods.md) do not count, and they still start on the node. The label works only while
  `nixkube.buildPods.enable` is on, because central then watches the nodes.

## A volume for the store

By default the store is on the node's disk. Give it a volume of its own:

```nix
nixkube.nodeBuilders.volume = {
  size = "60Gi";
  storageClassName = "topolvm";
};
```

- A build that writes too much fills its own volume, and not the node's disk.
- Builds give way when other volumes on the same disk wait for them. Without the volume, there is
  no limit on the speed of their I/O. The builder learns how long each volume waits when builds are quiet, so there
  is nothing to set for a slow disk.
- When builds give way, they keep 5 MB/s and 20 I/Os per second. A build that starts a database and has a time
  limit can fail there, and pass alone. Turn `fsync` off in a database that only a test uses.
- The StorageClass must have storage on each node. The pod's volume goes with the pod.
- **A node needs room for two volumes.** An update starts the new pod beside the old one, and with
  room for one volume the new pod waits for ever.
- The volume starts as a copy of what the builder runs, so a new pod needs some seconds more.

## The store of the host

On a node that shares the store of its NixOS host, a builder with a store of its own copies most of what the host
already has. Let it build into the host's store:

```nix
nixkube = {
  hostStore.enable = true;
  nodeBuilders.hostStore.enable = true;
};
```

This is new, so try it first on a cluster that you can set up again.

- **A node holds each path once.** What the host has is there for a build, and the output of a build is there for the
  host and for the pods of the node.
- **The builder is privileged.** The sandbox is the only wall around a build, as on a machine with a Nix daemon. A build
  that escapes is root on the node, and on a control-plane node it reaches the whole cluster.
  [What nixkube trusts](architecture/trust.md#a-node-builder-on-the-hosts-store) says whom the host then trusts.
- **It runs only on nodes whose host runs NixOS**, which have the label `nixkube/host=nixos`, and
  `nixkube/host-builder=true` from the check of `start-id` below. The other nodes get no node
  builder. When you have such nodes, set `nixkube.buildPods.lastResort = false`.
- **Builds can use KVM.** On a node whose `/dev/kvm` works, the builder offers `kvm`, and only a build that requires it
  gets the device. So a cluster can run NixOS VM tests. Turn it off with `nixkube.nodeBuilders.hostStore.kvm = false`.
- **A build can ask for `uid-range`**, and is then root over 65536 user ids of its own. If the host's nix.conf sets
  `start-id`, set the same value in `nixkube.pynixd.builder.nixConfig.settings`. With another value, the host and the
  builder could give two builds the same ids, so that node gets no node builder. The log of the node pod's container
  `host-check` says why. The node pod looks when it starts: after a change on the host, restart it.
  The builder Jobs take the ids after these, because the host's Nix ends every process on the node that has the user id
  of its next build, in a container too. If a host sets `id-count`, or a `start-id` of its own, choose a range for the
  Jobs that no host uses: a line `start-id = …` in `nixkube.pynixd.builder.nixConfig.extraOptions`. On nodes that have
  only 65536 user ids, such as rootless ones, set `nixkube.pynixd.builder.nixConfig.settings.auto-allocate-uids = false`.
- **An update can change the tables of the store's database** in a way that an older pynixd cannot use. The node
  pod's pynixd makes such a change, never the builder. A new builder that comes first waits for it, is not ready,
  and logs `waiting_for_schema`. The old builder takes the builds until then. nixkube writes the settings of its own
  version, so a pynixd that you replace with an older one can refuse them and not start.
- **The builder never collects garbage.** The host does, or the node pod with `nixkube.hostStore.gc.enable`. Paths that a
  build uses stay. A node with less than `nixkube.nodeBuilders.hostStore.minFree` MiB free gets no new build.
- **Build directories are apart from the store**, on the node's disk by default, where they hold at most
  `nixkube.nodeBuilders.hostStore.buildSize`, 60 GiB. Over that the kubelet evicts the builder, and its builds start
  again. With `nixkube.nodeBuilders.volume`, they get a volume of their own, and builds give way there when other volumes on the same disk wait. What a build
  writes to its outputs goes to the host's store, with no limit on its speed.

### Put builds behind everything else on the node

The kernel gives a pod one weight for the processor and the disk, and the builder's pod also brings the store paths that
your pods wait for. To give builds alone the lowest weight, make a place for them on each NixOS host:

```nix
{ pkgs, lib, ... }:
{
  systemd.slices.builds.sliceConfig = {
    CPUWeight = "idle";
    IOWeight = 10;
    MemoryMax = "50%"; # The most that all builds of the node hold together.
    MemorySwapMax = 0;
  };
  systemd.services.nixkube-builds = {
    wantedBy = [ "multi-user.target" ];
    before = [ "kubelet.service" ];
    restartIfChanged = false; # A restart ends the builds.
    serviceConfig = {
      Slice = "builds.slice";
      Delegate = "cpu io memory pids";
      DelegateSubgroup = "holder";
      ExecStart = "${lib.getExe' pkgs.coreutils "sleep"} infinity";
      OOMPolicy = "continue"; # One build without memory does not end the others.
      Restart = "always";
      TasksMax = "infinity";
    };
  };
}
```

Then name it:

```nix
nixkube.nodeBuilders.hostStore.buildCgroup = "/sys/fs/cgroup/builds.slice/nixkube-builds.service";
```

- **Do the hosts first.** On a node without the service the builder does not start, and its log says why.
- **When you stop the service, its builds end.** They run again on another builder that can take them now. Without one
  they fail, and the error names the service. The builder starts again and again until the service is back.
- **`IOWeight` works only when the kernel weighs the I/O of the disk**, with its `io.cost` controller or with the
  scheduler `bfq`. Do not go below 10: with `io.cost`, builds at weight 1 make the other programs wait longer.
- **With `io.cost` on, set `yield_disk_ms = null`** ([below](#how-far-builds-give-way)). The weight does its work, and its
  limit can make a sync of another program wait for seconds, on other volumes of the same disk too.
- **The memory of the builds then does not count as the pod's**, nor below the limit of all pods.
  `nixkube.nodeBuilders.memoryFloor` holds them back as before, and they never get more than `MemoryMax`. Raise it for a
  build that needs more than half of the node.

## How far builds give way

A build always costs the node a little: a busy processor or disk answers later. The defaults
keep that small. Change them in `nixkube.nodeBuilders.settings.stores.local.pressure`:

| Setting | Default | More of it |
| --- | --- | --- |
| `yield_cpu_least_cores` | 0.05 | builds keep more of a busy processor |
| `yield_disk_least_mb` | 5 | builds keep more MB/s of a busy disk |
| `yield_disk_least_ios` | 20 | builds that sync many small files keep more I/Os per second |
| `yield_disk_slowdown` | 0.1 | a slow volume may wait longer beside builds, here a tenth longer than usual |

On nodes that only build, turn it off, and builds take all of the processor and the disk:

```nix
nixkube.nodeBuilders.settings.stores.local.pressure = {
  yield_cpu = false;
  yield_disk_ms = null;
};
```

Keep the memory floor there too. Without it, a build that takes all memory can take the kubelet
with it.

To see why builds are slow on a node, have the builder log each limit that it lowers, and which volume waited:

```nix
nixkube.nodeBuilders.settings.developer.trace = [ "yielding" ];
```

## Limits

- Without [the host's store](#the-store-of-the-host), the inputs of a build come from central to the pod's own store. The first build on a
  node waits for them, and later builds find them there. A new pod starts with
  none of them.
- Without [a volume of its own](#a-volume-for-the-store), the store is on the node's disk, in a CSI volume, and
  so are the build directories. Kubernetes does not count them as the pod's storage, and gives them no limit. A
  build that runs can fill the disk.
- The builder removes old paths when the disk of its store is 80 % full, until it
  is 70 % full. These are `gc_high_watermark` and `stores.local.gc_target_usage` in `nixkube.nodeBuilders.settings`.
  pynixd gives a node no new build with less than
  `ranking.min_free_bytes` free, 2 GiB by default, in `nixkube.pynixd.controller.settings`. That value is for each
  store, also pynixd's own, and for [the volume of the build directories](#a-volume-for-the-store). Keep it well
  below the size of that volume. To keep more free in the stores of the nodes alone, set `min-free`, in bytes, in
  `nixkube.pynixd.builder.nixConfig.settings`: pynixd adds it for the builders. Keep it above the free space at which
  the kubelet evicts pods, 10 % of the disk by default, or 15 % where the images are on the same disk.
- `nixkube.nodeBuilders.maxJobs` is the most builds on one node, 16 by default. pynixd
  lowers it while the node is under pressure.
- The builder Jobs of `nixkube.pynixd.builder` are off, because this DaemonSet takes
  their place. Set `builder-max` in `nixkube.pynixd.controller.settings` to keep them.
