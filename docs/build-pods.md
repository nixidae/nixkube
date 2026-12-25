# Build pods

With `nixkube.buildPods.enable`, pynixd's central can run a build in a pod
of its own. The pod starts for one build and ends after it. This page says
what such a pod costs, and which builds to keep out of them.

A build pod is a spike (nixidae/nixidae#1560). pynixd's design pages have the
details: [the first design](https://nixidae.org/pynixd/design/build-pods.html) with
its measurements, and
[one store per container](https://nixidae.org/pynixd/design/build-pod-isolation.html),
which replaces parts of it.

## The fixed cost

A build pod costs time that is not the build: Kubernetes starts the pod,
the node gets the inputs, pynixd starts in the pod, and central reads the
result. For a small build this cost is larger than the build.

Measured on a QEMU node, a busybox input (37 MiB), 5.8 s in all, in a pod
that central copied the inputs to:

| part | seconds | who pays it |
| --- | --- | --- |
| create to container running | 1.6 | Kubernetes: scheduling, volumes, container start |
| container start to first log line | 1.1 | Python's start in the pod |
| server start | 1.0 | pynixd in the pod |
| inputs | 0.26 | central to the pod, over SSH |
| build | 0.68 | the build |
| last log line to result | 1.0 | the kubelet, which checks for the container's end once a second |

The inputs grow with the closure: 1.5 s for 210 MiB, 3.3 s for 378 MiB.
About 5.4 s stays the same for every build.

Two parts are different in a pod of nixkube:

- No input is copied to the pod. The node gets the paths that it does not
  have, and mounts each input into the pod.
- The pod opens a connection to central, and central reads the result from it. It
  does not wait for the end of the container, so the last row does not apply.

A runner pod (`nixkube.buildPods.runner`) starts two containers, and the
builder waits for the controller. The controller's `postStart` hook waits
until pynixd in the controller has started and prepared the build. So the
time to container running includes pynixd's own start, and the parts
overlap. A busybox build in a runner pod took 5.9 s in all, in two runs.

## Builds that a pod refuses

A build pod has no network. So it refuses a fixed-output derivation, such as the
download of a source, and central tries another place: itself or a builder pod. The
build log then has this line, and nothing is wrong:

```text
pynixd: build failed on buildpods-x86_64-linux, retrying: ... a build pod without a runner has no network for a fixed-output build
```

When no other place can take the build, it fails. That happens when the derivation
asks for a feature that only build pods offer.

A runner pod keeps the network, and builds fixed-output derivations. Where the
cluster enforces NetworkPolicy, the download can use only the ports 443 and 6443.
A runner pod refuses these builds:

- One with a builder that is part of Nix, such as `builtin:fetchurl`.
- An impure derivation, and a check or a repair of a path.
- One that needs the feature `recursive-nix`, `builder-rpc-v0`, `reapi` or
  `uid-range`.
- One whose arguments and environment are larger than 1 MiB, or that a pod cannot
  hold, such as text that is not UTF-8.

## Drain a node

A drain ends the build pods of the node at once. Their builds start again from the
beginning on another node, and this counts as no failure:

```sh
kubectl drain NODE --ignore-daemonsets --delete-emptydir-data
```

A build pod has an `emptyDir`, so `kubectl` refuses the drain without
`--delete-emptydir-data`. It needs no `--force`. To let the builds end first, cordon the
node, and drain it when its build pods are gone. For a node with a node builder, see
[Restart or remove a node](node-builders.md#restart-or-remove-a-node).

## Send small builds elsewhere

A build that takes a few seconds on central or on a long-lived builder
takes several times as long in a build pod. Keep build pods for builds that
are long, or that need the pod's own CPU and memory.

Central does part of this itself. It ranks the stores by points, and a store
loses points for each second that a build there costs besides the build. For
a build pod store, those seconds include the fixed cost, which the store
learns from each pod that ends. Until the first pod ends, central counts 1 s
(pynixd's `ranking.remote_setup_seconds`). So central builds a derivation
itself, or gives it to a long-lived builder, when one has room. When those are
busy, the build can still go to a pod. For one client, central runs at most
the client's `max-jobs` builds itself.

A cluster with many small builds wants [a builder on every node](node-builders.md).
The build pods then get what does not fit there.

A build pod without a memory limit can take all the memory of its node.
`nixkube.buildPods.limitMemory` makes its request the limit.

To keep a build out of pods completely:

- Set `nixkube.buildPods.mandatoryFeatures`, for example to
  `[ "big-parallel" ]`. Then only a build that asks for that feature goes to
  a pod.
- A derivation with `preferLocalBuild = true` waits for a slot on central.
  It goes elsewhere only when that wait is more than ten times what it costs
  to send the build elsewhere (pynixd's `ranking.prefer_local_weight`).
- `nixkube.buildPods.maxBuilds` limits how many pods of one system run at
  once.
