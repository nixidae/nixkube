# A build runs on a node builder

With `nixkube.nodeBuilders.enable`, each node where a build can make its sandbox has a
pod that waits for builds. This page follows one build through that pod. It starts when a client asks pynixd for a
build, and ends when the outputs are in pynixd's store. On the way, it shows why the
pods beside the build do not pay for it.

[A builder on every node](../node-builders.md) shows how to turn it on, and has the
options. [Where Nix builds run in
Kubernetes](https://nixidae.org/pynixd/design/kubernetes-builds.html) says why it
works this way, with the measurements.

## The words

[How nixkube works](index.md) explains the words of all these pages. This page needs
a few more:

- **Node builder**: the pod on each node that takes many builds and stays. It runs a
  pynixd of its own. When this page says *pynixd* alone, it means the cluster's.
- **Cgroup**: a group of processes with common limits. The kernel enforces the limits.
  Groups are in groups, and a limit holds for everything inside.
- **Request** and **limit**: a pod's request is the memory that the Kubernetes
  scheduler counts for it. Its limit is the most that it may hold. A pod can use more
  than its request when it has no limit.
- **Placeholder pod**: a pod that does nothing. Only its request matters.
- **Page cache**: copies of files that the kernel keeps in free memory. It drops them
  when a program needs the memory.

## The path of a build

```{graphviz} node-builder.dot
```

1. **The node builder connects to pynixd** when its pod starts, and keeps the
   connection open. So a build needs no new pod. The builder reports the memory and
   the load of its node over the same connection.
2. **pynixd picks a node.** It knows how much memory the builds of each node may use
   now. When it built the package before, it prefers a node that has as much memory as
   the package needed then. A builder with less than 256 MiB for its builds gets none.
   When all are busy, the build waits.
3. **pynixd sends the inputs** that the pod's store lacks. The store is a volume from
   nixkube on the disk of the node, and it goes with the pod. The first build after an
   update waits for its inputs, and later builds find them.
4. **The builder makes a cgroup for the build**, inside the cgroup of all builds, and
   starts the build there in Nix's sandbox.
5. **pynixd copies the outputs** into its own store and answers the client.

## Who holds the memory of a node

Nobody knows how much memory a build needs before it ran once. So the node builder asks
for no number. Its builds may use what is free, and they give it back when another pod
needs it.

```{graphviz} node-builder-memory.dot
```

**The limit over all builds moves.** Ten times a second while a build runs, the builder's pynixd reads how much
memory the node has free. It sets the limit to what the builds hold now, plus what is
free above the *floor*. The floor is `nixkube.nodeBuilders.memoryFloor`, 2 GiB by
default.

- *A build grows.* It takes free memory, and the limit stays where it is. So a build
  that grows very fast still meets a limit that is there already. Nothing has to notice
  it in time.
- *Another pod grows.* Free memory falls, and the limit falls with it. The floor is the
  room that the pod can take between two looks.

**At the limit, the kernel ends one build.** First it drops the page cache of the
builds. When that is not enough, it ends one whole build, with all of its processes. It
looks for that build only inside the cgroup of the builds. So it cannot take a process of
another pod, or the builder itself. Builds get no swap.

**The limit of all pods counts too.** The kubelet can reserve memory for the system, and
then all pods together have less than the node. A container cannot see that limit.
Without it, the pods could reach their common limit while the node still has memory free,
and the kernel could end the whole builder. So nixkube's NRI plugin shows the builder
three files with these numbers. The floor stays free below both.

**The builder makes room before the kernel has to swap.** Page cache counts as free memory, but the
kernel does not take only page cache. To make room for a build, it can also swap out a service
that did nothing for a while. So the builder makes the room first. It keeps the floor
really free, and asks the kernel to drop page cache for it and to swap nothing. The page
cache of the builds goes first, then that of the builder itself, and that of other pods
last. The node's own services, such as containerd and the kubelet, are not asked. This needs
Linux 6.9. On an older kernel the log says so
(`memory_floor_may_swap`), and the kernel chooses.

**The builder itself cannot take memory from other pods.** The right to do so is also the right to
swap every pod out. So a second container of the pod, `node-memory`, has it. The builder tells that
container only that the node is short of memory. `node-memory` looks for itself, takes no more than
what is missing from the floor, and swaps nothing. It runs no build and has no Linux capability.

**Other pods lose page cache only for builds.** They give it up while a build of the builder runs, and for 30 seconds after
the last one. Then a larger floor makes your pods read more from disk. A build in a build pod gets no such help: there the
kernel makes room, as for any pod. Two rules limit what your pods lose:

- *The builder first.* While the builder itself holds more than 768 MiB of page cache, it gives only its own.
- *In use, or nothing left.* When pods read back what they lost, or have less than what is missing, `node-memory` waits
  before it takes from them again: one second first, then twice as long each time, up to a minute. After each wait it takes at most 512 MiB, and watches for as long again whether
  that comes back. So on a node where the floor can never be free, such as one where a driver holds most of the memory, your
  pods can lose their page cache about once a minute while builds run.

**The kernel swaps only as its last resort while builds run.** A build that writes large files
needs memory in one piece. To get it, the kernel can swap out other programs, also when
much memory is free. So `node-memory` changes two settings of the node while the builder says that a build runs:
`vm.swappiness` to 1, and `/sys/kernel/mm/lru_gen/enabled` to 0. The kernel then takes
page cache for as long as there is enough. `node-memory` writes your values back 30 seconds
after the last build. When the builder is killed, it does so too.

- **They are settings of the whole node.** They count for your own programs too. A program
  that needs more memory than it can have still swaps, and is not ended.
- **A `node-memory` that is killed cannot write your values back.** The next one does, from a file on
  the node. When no other one starts, the node pod does, as soon as the container is removed. Do not remove
  nixkube from a node while a build runs there: nothing is left to do it.
- **With `vm.swappiness` at 0 on your node, it changes neither.**

**The builder needs no privilege for this.** A container normally cannot make cgroups, or
write settings of the node. The NRI plugin makes the container's own cgroup writable. It
also gives `node-memory` four files of the node to write, which keep other programs out of
swap. It does so only in nixkube's own namespace, for the containers that two
[annotations](../annotations.md) name.

On [the host's store](../node-builders.md#the-store-of-the-host) the container is privileged. Else it has seven
Linux capabilities, which is less than a container runtime gives by
default. They let pynixd give files to a build user, delete what that user made, and set up the
user namespace of a build. The file with your node's own values holds at most 64 KiB.

## The processor and the disk

A Kubernetes node shares a busy processor by request. The builder's pod has a small
request, but not nothing, and pynixd needs it to answer in time. Its builds would get the
same share. So the builder moves two more limits over all of its builds:

- **The processor.** Ten times a second, the builder looks at the last half second, and
  gives builds what the node left idle. When nothing is idle, their part becomes half of
  what it was, again and again, until the other programs have what they want. Builds keep
  a twentieth of one core.
- **The disk**, only with a [volume of its own](../node-builders.md#a-volume-for-the-store). While
  no other volume on the same disk is in use, builds have no limit. When an I/O of
  another volume takes too long, their part becomes half. Too long is more than 2 ms, and
  more than that volume usually needs while builds do almost nothing. The builder
  learns that time, and forgets it after a minute. So a volume that is always slow does
  not hold builds back. A long wait while builds do almost nothing does not lower their
  part. Builds keep 5 MB/s and 20 I/Os per second.
  The kernel counts a large file as one write, and it goes to the disk as a whole. So a few
  I/Os of your pods still wait, for as long as the disk needs for such a write.

The kernel has priorities for both, and builds have the lowest. But a priority counts only
inside the pod for the processor. For the disk it counts only with an I/O scheduler, and
fast disks often have none. A limit counts against everything.

The disk needs a volume of its own for a reason. On a shared file system, another program's
`fsync` waits for data of the builds too. A limit makes that data slower, and the other
program waits longer.

## What the scheduler sees

The scheduler counts requests, and not what pods use. The node builder requests 256 MiB,
so without more the scheduler would fill the memory that builds hold with new pods.

1. **The builder writes what its builds hold into the request of the placeholder pod.**
   It looks once a second, and writes in steps of 512 MiB. It raises the request at once,
   and lowers it after the builds held less for 30 seconds.
2. **A new pod goes to another node**, when one has the room.
3. **When no node has it, the scheduler removes the placeholder.** It has the lowest
   priority of all, below the build pods and the builder. Your pod gets its place. No
   build ends for this. One can end later, when your pod uses the memory.
4. **Kubernetes makes a new placeholder**, and the builder writes the request again. When
   the node has no room for it, the request stays as it is until there is.

For this the builder has a service account of its own. It may list and resize the pods in
nixkube's namespace, and nothing else.

The builder does not request the memory for itself. Then the scheduler would remove the
builder, with all of its builds.

## When the kernel ends a build

A build that was ended for memory did nothing wrong, so pynixd tries it again. The log of
the client says each time what happens.

- **It ran alone, on more than one processor core.** The builder tries it at once with
  half of the cores. Fewer cores often need less memory.
- **Others took the memory.** pynixd compares what the build held with the most memory
  that the builds of this node ever had. When twice the build fits in that, other pods or
  other builds were in the way. The build waits for a node with twice that memory free.
  After 10 minutes, it takes any node.
- **It is too large for the node.** The build ran alone, and twice what it held does not
  fit. It goes to a [build pod](../build-pods.md) at once. The same happens after 10 kills.

A build pod gets twice the memory that the build held, as its request and as its limit. So
the scheduler finds a node that has the room, and the build cannot take more. When the
build reaches the limit, it starts again in a pod of twice the size. At
`nixkube.buildPods.memoryBytes` it fails.

Build pods come last because of what the scheduler counts. A node can look empty while its
pods use much more than they requested. A build pod on such a node takes that memory from
them. A build that waits does not.

One rule lets builds leave a cluster that is full. When no node has memory for any build
for 10 minutes, waiting builds may use build pods too.

## What your pods notice

| Resource | What protects your pods | What they can still notice |
| --- | --- | --- |
| Memory | The floor, and the limit over all builds. Your programs stay out of swap. | Builds can push out your pods' page cache, so files are read from disk again. A build pod changes no setting of the node, so beside one the kernel can still swap. |
| Room to start | The placeholder has the lowest priority | Nothing |
| Processor | Builds get what is idle | For one or two seconds, builds still hold cores that your pod wants. |
| Disk speed | With a volume for the store, builds give way when others wait. Without one, pynixd only starts fewer builds. | With a volume, some I/Os still wait for a build. Without one, a build that runs can slow the disk. |
| Disk space | With a volume for the store, a build can fill only that. Without one, pynixd only starts no build on a node whose disk is nearly full. | A build that is too large goes to a build pod, which writes to the node's disk (nixidae/nixidae#2210). |

Other work comes first, and this has a price. A build that does not fit beside your pods can
wait for a long time, and a build that was ended has lost its work. When builds must not
wait, give them nodes of their own, or let your pods request what they use.

## An update

1. **The new pod starts beside the old one**, connects, and takes builds.
2. **The old builder says that it leaves.** pynixd gives it no new build.
3. **The old builder ends when pynixd has its last output.** Kubernetes waits for that for
   `nixkube.nodeBuilders.drainSeconds`, one hour by default. A build that needs longer
   starts again on another builder.

Until the old pod is gone, both builders hold memory, and one placeholder stands for
both. The new builder writes its request: what its own builds hold, plus what the old
builder asked for. The old one writes nothing after the new one is ready, so its part
stays the same until its pod is gone. The request is then too high when an old build
ends, and too low when one grows.

## A node that goes

An update keeps the node. A cordon says that the node may go, and another rule holds.

1. **The builder named its node** when it registered, with the taints that
   `nixkube.node.tolerations` tolerates. pynixd watches the nodes, and compares the two
   before it gives the builder a build. A cordoned node, one that is not Ready, or one
   with another taint gets none.
2. **pynixd writes how many builds are left** on the node, as the annotation
   `nixkube.nixidae.org/builds`. It removes the annotation when the node takes builds again.
3. **The builder leaves only when something evicts it.** `kubectl drain` and a
   `NixOSRollout` do not, but an autoscaler may. pynixd then waits for the builds for
   `nixkube.nodeBuilders.nodeDrainSeconds`, 10 minutes by default. After that it takes
   them back and closes the connection, and they start again on another node.
4. **A `NixOSRollout` reads the annotation** after its drain, and restarts the node at
   zero, or after the same time. No annotation is no zero: pynixd has not seen the cordon yet.

## When something fails

| What fails | What happens |
| --- | --- |
| The builder's pod disappears | Its builds go back to pynixd's queue. This counts as no failure of the build. |
| pynixd restarts, or [a second pynixd](../guides/high-availability.md) takes over | The builder connects again within a minute after pynixd serves again. It can take a minute longer when the old pynixd went silent, as on a node that lost its network. With two pynixd, it takes some seconds after the takeover. Each build starts again when its client asks again. |
| The builder cannot reach the Kubernetes API | The placeholder keeps its last request, and the builds go on. |
| The builder's container has no writable cgroup | The builds have no common limit. The log of the builder has `memory_floor_off`. |
| The kubelet's limit for all pods is not visible | The floor counts the memory of the node only. The log has `memory_floor_shared_limit_missing`. |
| The free memory of the node falls below the kubelet's own threshold | The kubelet evicts pods, and the builder is among the first. So keep the floor well above that threshold, which is 100 MiB by default. |

## Where in the code

`pynixd_nixkube` is in `pkgs/pynixd-nixkube`, and `src` is in `pkgs/nixkube`. The second
table is about the project pynixd.

| Part | File | Definition |
| --- | --- | --- |
| The node builder and the placeholder | `kubenix/node-builders.nix` | `DaemonSet` |
| The builder's start, and its end | `pynixd_nixkube/builder_main.py` | `_main` |
| The writable cgroup, and the limit of all pods | `src/nri/cgroup.py` | `delegation_mounts` |
| The build pods | `kubenix/build-pods.nix` | `template`, `store` |

| Part, in pynixd | Module | Definition |
| --- | --- | --- |
| The cgroups of the builds | `pynixd_store.builder.cgroup` | `builds` |
| The limit that moves | `pynixd_store.builder.memory_floor` | `builds_limit`, `keep` |
| The request of the placeholder, also during an update | `pynixd.store.pod_request` | `follow`, `read_room` |
| Whether a node may take a build | `pynixd.placement` | `leaves_builds_nothing`, `takes_after_kill` |
| Squeezed, or too large | `pynixd.execution` | `outgrew` |
| When a build pod may take it | `pynixd.allocator` | `lacks_memory` |
| The size of a build pod | `pynixd.pod_size` | `size_pod` |
| A builder that leaves | `pynixd.instance` | `Server.leave` |
| Whether the node of a builder takes builds | `pynixd.provisioning.kubernetes` | `NodeCache.refusal` |
| The time for the builds of a node that goes | `pynixd.reverse_server` | `let_go` |
| The number of builds on a node | `pynixd.provisioning.node_builds` | `wanted`, `NodeBuilds` |
