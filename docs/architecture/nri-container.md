# A container gets its store through NRI

You apply a pod with a store path in its command, and no volume. Kubernetes puts
the pod on a node, and the container runtime there asks nixkube about each
container. At the end, the container runs and has its programs in `/nix/store`.
This page follows one container from that question to its first command, and then
to its removal. [Mount a store with NRI](../guides/nri.md) shows how to write the
pod. [A pod starts with a CSI volume](csi-volume.md) is the other way.

## The words

- **Store path**: a directory or a file such as `/nix/store/…-hello-2.12`. It
  holds one package, and its content never changes.
- **Closure**: a store path together with every store path that it needs to run.
- **Nix store**: the directory with the store paths. Each node has one for all
  its pods.
- **Cache**: a server with store paths that are already built.
- **Garbage collector (GC)**: the program that deletes store paths that nobody
  uses. A **GC root** is a link that says "keep this path and its closure".
- **Kubelet**: the Kubernetes program on each node that starts pods.
- **Container runtime**: the program that makes containers for the kubelet, such
  as containerd or CRI-O.
- **NRI**: the interface through which the container runtime asks a plugin about
  each container before it creates it. The plugin can change the container or
  refuse it. nixkube is such a plugin.
- **Hook**: a program that the runtime runs while it makes a container. The
  command of the container does not start before the hook ends.
- **Mount namespace**: the list of mounts that a process sees. Each container
  has its own.
- **System**: the processor and the operating system of a node, such as
  `x86_64-linux`.
- **Node pod**: nixkube's own pod on each node. It holds the NRI plugin and a
  **store server**, the program that adds paths to the node's store.

## From the question to the command

```{graphviz} nri-container.dot
```

Blue boxes ask, green boxes are nixkube, yellow is data on the disk, purple is
another program, and red is a failure. A dashed arrow is data that moves.

1. **nixkube connects to the runtime** when the node pod starts, and again each
   time the connection breaks. nixkube asks for two events: a container that is
   about to be created, and a container that is removed.
2. **The runtime asks about the container.** The question has the annotations of
   the pod, and the command and the environment of the container. The container
   does not exist yet. The runtime waits only two seconds for the answer, unless
   its configuration says otherwise.
3. **nixkube finds the store paths.** It looks for them in the command, the
   arguments, the environment and nixkube's own annotations. So an annotation is
   not necessary when the command has a store path. A pod can also name a bundle
   ([NixKubeBundle](../bundles.md)), an object with the paths for each system.
   nixkube changes nothing in these cases: there is no path, something is already
   mounted at `/nix`, an annotation excludes the container, or the pod runs in a
   confidential virtual machine.
4. **nixkube answers with a hook.** The answer cannot wait for a download, but a
   hook can. From here, steps 5 and 6 happen at the same time.
5. **The store server gets the paths.** nixkube asks the store server on the
   same node for each path. The server downloads the closures that the node does
   not have, from the cluster's pynixd and then from the public caches. NRI does
   not build your package: a path that no cache has is a failure. nixkube then
   makes a GC root for each path, in a directory with the runtime's ID of the
   container.
   [The node's store](../node-store.md) explains the server.
6. **The hook holds the container.** The runtime makes the container's process,
   its mount namespace and its files, and runs the hook. The hook tells nixkube
   which process it is, and waits. nixkube sends a sign of life every ten seconds.
   The hook gives up only after 30 seconds of silence, so a long download is not
   a problem for it.
7. **nixkube mounts the closure at `/nix`** in the container. The next section
   shows how. The mount is read-only unless the pod asks for a writable one.
   nixkube also mounts the files that the annotations want outside `/nix`. It
   makes the files that a bundle wants in the root filesystem.
8. **The command starts.** nixkube tells the hook that it is done, the hook ends,
   and the runtime starts the command. nixkube writes the event
   `NixBuildSucceeded` on the pod, also when it only downloaded. When the cluster
   has a pynixd, the node offers it a copy of the paths in the background.
   [The parts in the cluster](cluster.md) says which paths pynixd takes.

## How `/nix` gets into the container

The runtime does not mount `/nix`, and neither does the hook. nixkube starts a
**mount process**, which does it from outside while the hook holds the container.

```{graphviz} nri-mount.dot
```

The container sees only its own mounts, so the mount must be in its namespace. But
the store of the node is not visible from there. The mount process solves this in
order:

1. It builds the `/nix` tree in a mount namespace of its own. The default is one
   mount that shows the whole closure. On a kernel that cannot do that, there is
   one read-only mount for each store path.
   [How a pod sees the store](../store-presentation.md) compares the ways. A third
   one makes the tree on the disk before the mount process starts.
2. It takes a copy of the mounts, not of the files. The copy belongs to no
   namespace yet.
3. It enters the namespace of the container, and puts the copy at `/nix`.

Then the mount process ends, and its own namespace goes with it. The node keeps none of
these mounts, and there is nothing to unmount later.

## Two other ways

**A pod store.** The annotation `nixkube.nixidae.org/store-volume` names an
`emptyDir` volume of the pod. Its containers then share one `/nix` on that volume,
and can add store paths to it. The paths from the node stay read-only. The
annotations or the bundle must name every path of that store. A container whose
command names another path does not start. [Annotations and attributes](../annotations.md) has the details.

A container with a pod store can also ask for more paths while it runs, when its
namespace may. nixkube puts a socket in the container and listens on it. For each
request, the store server gets the paths, and nixkube mounts them read-only in the
container that asked. [Mount a store with NRI](../guides/nri.md) shows how to ask.

**A virtual machine.** Kata Containers runs a pod in a virtual machine, where the
mount process cannot reach it. So nixkube shares a directory of the node as `/nix`, and
puts a small program in front of the command. That program waits in the container,
in place of the hook, until nixkube has filled the directory.
[Compatibility](../compatibility.md) lists what this way cannot do.

## When a step fails

NRI has one large difference from a CSI volume: **a container starts without
`/nix` when nixkube is away or answers too late.** The kubelet knows of no volume,
so nothing makes it wait. A container that nixkube *refuses* is not created.

| What is wrong | What you see |
| --- | --- |
| nixkube does not run on the node yet, or NRI is off | The container starts without `/nix`. A command in `/nix/store` fails with `no such file or directory`. nixkube writes no event. |
| nixkube answers after the time limit | The same. The runtime also closes the connection, and nixkube connects again. |
| nixkube refuses: a wrong annotation, no path for the node's system, or a bundle that does not exist | The container is not created. Its status has the reason. |
| No cache has the path, or the mount fails | `NixBuildFailed` on the pod. The hook fails with the reason, and the container does not start. |
| The download takes more than `nixkube.nodeBuildTimeout`, five minutes by default | The same as a path in no cache. |

The kubelet tries again and waits longer after each failure. Each attempt is a new
container for nixkube, but the node keeps the paths that it already has. The kubelet
does not try again when the container ended and the pod has `restartPolicy: Never`.
For containerd, a container with a failed hook counts as ended.

When the same failure comes again in a pod, nixkube counts the event up and keeps its
first text (nixidae/nixidae#2121). The status of the container has the newest reason.

What happens after a late answer and after a refusal comes from the source of
containerd 2.4.1 and CRI-O 1.38.0. [Mount a store with NRI](../guides/nri.md) shows a
setting of containerd that refuses a container while nixkube is away. It does not
help against a late answer.

**When nixkube restarts**, running containers keep their `/nix`: the mounts are
theirs. A container whose hook waits at that moment fails, because the new nixkube
does not know its download. A container that is created before nixkube is back
starts without `/nix`.

[A pod does not start](../guides/troubleshooting.md) lists the events.

## When the container goes away

1. **The runtime tells nixkube** that the container is removed. nixkube stops a
   download that still runs for it. The mounts went away with the container.
2. **nixkube removes the directory** of the container, and the GC roots in it. This
   is the *sweep*: it removes what nixkube made for a container, and no store path.
   It also asks the runtime which containers exist, and removes the directories of
   all others. It runs every 30 seconds and at each connection too, because the
   runtime does not report every removal.
3. **The garbage collector deletes the store paths**, as it does for a
   [CSI volume](csi-volume.md). A path stays for at least one hour after it came to
   the node. A new container that needs it again then starts faster.

## Where in the code

"Start" is a step from the question to the command, and "End" is a step when the
container goes away. The `src` directory is in `pkgs/nixkube`.

| Step | File | Definition |
| --- | --- | --- |
| Start 1: the connection | `pkgs/grpclib-nri/src/grpclib_nri/server.py` | `NriServer` |
| Start 1: the plugin and its checks of the kernel | `src/nri/server.py` | `nri_serve` |
| Start 2 to 4 | `src/nri/server.py` | `NriPlugin.CreateContainer` |
| Start 3: the paths and the annotations | `src/nri/annotations.py` | `extract_container_store_paths` |
| Start 3: the bundle | `src/nri/bundle.py` | `parse_values`, `substitute_container` |
| Start 5 to 8, in order | `src/nri/server.py` | `NriPlugin._run_build_task` |
| Start 5: get the paths, make the roots | `src/nix/build.py` | `fetch_packages` |
| Start 6: the hook | `pkgs/nri-wait/nri_wait/__init__.py` | `check_build_status`, `wait_for_completion` |
| Start 6: what the hook talks to | `src/nri/zmq.py` | `ZeroMQServer` |
| Start 7: which way to show the closure | `src/presentation.py` | `nri` |
| Start 7: the mount process | `src/nri/mount.py` | `mount_in_container`, `_mount_worker` |
| Start 7: one mount for each path | `src/nri/farm.py` | `build_farm` |
| Start 7: the files of a bundle | `src/nri/rootinit.py` | `apply` |
| A pod store | `src/nri/pod_store.py` | `prepare_pod_store` |
| A request from a running container | `src/nri/store_requests.py` | `StoreRequests` |
| A virtual machine | `src/nri/vm.py` | `prepare_waiter`, `waiter_args` |
| Failures | `src/nri/server.py` | `nri_error_handler`, `failure_reason` |
| End 1 | `src/nri/server.py` | `NriPlugin.StateChange` |
| End 2 | `src/nri/cleanup.py` | `garbage_collect_stale_volumes` |
| End 3 | `src/gc_task.py` | `gc_loop` |
