# A pod starts with a CSI volume

You apply a pod that has a nixkube volume, and Kubernetes puts it on a node. At
the end, the container runs and has its programs in `/nix/store`. Between the
two, nixkube gets the programs onto the node and mounts them. This page follows
that work, and then the clean-up when the pod goes away.
[Mount a store with a CSI volume](../guides/csi.md) shows how to write the pod.

## The words

- **Store path**: a directory or a file such as `/nix/store/…-hello-2.12`, which
  holds one package and never changes.
- **Closure**: a store path together with every store path that it needs to run.
- **Nix store**: the directory with the store paths, one for all pods of a node.
- **System**: the processor and the operating system of a node, such as
  `x86_64-linux`.
- **Nix expression**: a program that says how to build a package.
- **Flake reference**: the address of a repository with such programs.
- **Evaluate**: to run the program, and so to learn what to build.
- **Cache**: a server from which a node downloads store paths that are already
  built.
- **Signature**: the proof that the owner of a key made or checked a store path.
- **pynixd**: the cluster's own cache and build server, which is optional.
- **GC root**: a link that tells the garbage collector (GC) to keep a store path
  and its closure.
- **Kubelet**: the Kubernetes program on each node that starts pods.
- **Container runtime**: the program that the kubelet uses to start containers.
- **CSI**: the interface through which the kubelet asks another program, the
  *driver*, to mount a volume.
- **Node pod**: nixkube's own pod on each node, with the CSI driver in it.
- **Store server**: the program in the node pod that adds paths to the node's
  store.

## From the pod to the container

```{graphviz} csi-publish.dot
```

Blue boxes ask, green boxes are nixkube, yellow is data on the disk, purple is
another program, and red is a failure. A dashed arrow is data that moves. Any
step can fail, not only the one with the red arrow.

1. **Kubernetes picks a node.** nixkube has no part in the choice. The scheduler
   does not know which nodes already have the paths.
2. **The kubelet calls the driver.** It sends the attributes of the volume, the
   name of the pod, and the directory where it wants the volume. The call goes
   over a socket on the node. The *node driver registrar*, a small program of
   the Kubernetes project in the node pod, told the kubelet about the socket. The
   kubelet starts no container of the pod before the driver answers.
3. **The driver reads the pod.** If the volume is already mounted, the driver
   answers "done" at once. The kubelet can ask again after a restart, when the pod
   still runs. Otherwise the driver asks the API server for the pod object,
   because the pod can name more store paths than the volume does. A pod that is
   gone or ending gets no mount.
4. **The driver decides what the volume holds.** That is two things together:
   - *The package of the volume.* It is a store path for the system of the node,
     or a key of the pod's [NixKubeBundle](../bundles.md). Without those, the
     driver takes `flakeRef`, and then `nixExpr`.
   - *The paths that the pod names*, for example in its command or its
     environment.
5. **The store server gets the paths.** The driver asks the store server on the
   same node for each path. The server does nothing for a path that the node has.
   It downloads the others with their closures: from the cluster's pynixd, then
   from the public caches. It accepts only a path with a signature that it trusts.
   A flake or an expression is different. `nix build` evaluates it on the node,
   and the store server builds what no cache has. It builds on the same node: a
   node sends no build to the cluster's builders.
   [The node's store](../node-store.md) explains the server.
6. **The driver protects the paths.** It makes a GC root for each package, in a
   directory with the ID that the kubelet gave the volume. The garbage
   collector then keeps the closure as long as the volume exists. Before the roots
   exist, the open connection to the store server protects the paths.
7. **The driver makes the closure visible.** The store of the node has the paths
   of every pod, and this pod must see only its own. So the driver makes one
   directory that shows this closure and nothing else. It also contains the
   database that Nix commands in the pod read. There are three ways to make the
   directory without a copy of the files.
   [How a pod sees the store](../store-presentation.md) compares them.
8. **The driver mounts the directory** where the kubelet asked. With
   `readOnly: true`, nothing can write to it. Without it, writes go to a separate
   directory of this volume, and never to the store of the node.
9. **The container starts.** The driver answers the kubelet and writes the event
   `NixVolumeMount` on the pod. The kubelet gives the container the `nix`
   directory of the volume as its `/nix`, and the container runtime starts it.
10. **The node offers a copy to the cluster.** When the cluster has a pynixd, the
    node sends it the closure, in the background. A closure from a public cache
    arrives, and the next node gets it from pynixd. With the default settings,
    pynixd refuses a path that only this node built, because it does not trust the
    node's signature (nixidae/nixidae#2098).

## When a step fails

The pod waits in `ContainerCreating`. For most failures, the driver writes a
warning event on the pod, with the reason and the end of Nix's output. It gives
the same error to the kubelet, which writes it in the event `FailedMount`. When a
step fails again, nixkube's event keeps its first text (nixidae/nixidae#2121). So
read the newest error in `FailedMount`.

The kubelet calls the driver again, and waits longer after each failure. So
a pod starts by itself when the missing path arrives in a cache.
[A pod does not start](../guides/troubleshooting.md) lists the events.

| What is wrong | What you see |
| --- | --- |
| nixkube does not run on the node | `FailedMount` from the kubelet: it knows no such driver. The pod waits until the node pod is there. |
| No cache has the path, or the build fails | `NixBuild` from nixkube, for a download too, and `FailedMount` from the kubelet. |
| The mount fails | `NixVolumeMountFailed` from nixkube, and `FailedMount`. The driver removes what it made, and the next call starts clean. |
| The volume and the pod name no store path, or `presentation` has a wrong value | `FailedMount` with the message. nixkube's own event is on the node pod. |
| The work is too slow | `FailedMount` with a deadline error. |

**A slow volume.** The kubelet waits two minutes for one call. This limit is
fixed in Kubernetes. When it passes, the kubelet stops the call and calls again.
The work is not lost: each path that is complete stays in the store, and the next
call gets only the others.

One build or one download that needs more than two minutes is different. It can
start again with each call, and then the pod never starts. Build such a package
somewhere else, push it to a cache whose signatures the nodes trust, and name its
store path.

## When the pod goes away

```{graphviz} csi-cleanup.dot
```

1. **The kubelet stops the containers**, and asks the driver to unmount the
   volume.
2. **The driver unmounts the volume**, and looks in the kernel's list of mounts
   to be sure. If the mount is still there, the driver answers with an error. The
   pod stays in `Terminating`, and the kubelet asks again. A false "done" is
   worse: the kubelet never comes back, and the mount stays for ever.
3. **nixkube removes what belonged to the volume.** This *sweep* runs in the
   background, only after an unmount. It looks at each GC root and each
   volume directory. It deletes those whose volume the kubelet does not list and
   the kernel does not mount. So it also finds what an earlier failure left.
4. **The garbage collector deletes store paths.** It runs every 30 to 60
   minutes. With pynixd on, it first offers pynixd a copy of the store, as in step
   10 above. Then it asks Nix to delete each path that came to the node more than
   one hour ago. Nix refuses the paths that a GC root keeps. So the paths of a
   deleted pod can stay until the next run, and the same pod then starts faster.

On a node that shares the store of its host, this collector does not run. The
host does that work, or pynixd with `nixkube.hostStore.gc.enable`.

## Where in the code

"Start" is a step from the pod to the container, and "End" is a step when the pod
goes away. The `src` directory is in `pkgs/nixkube`. CSI says *publish* for mount
and *unpublish* for unmount.

| Step | File | Definition |
| --- | --- | --- |
| The driver and its properties in Kubernetes | `kubenix/csidriver.nix` | `CSIDriver` |
| The node pod and the registrar | `kubenix/daemonset.nix` | `nodeDaemonSet` |
| Start of the driver, the store server and the collector | `src/cli.py` | `async_main` |
| Start 2: the call arrives | `src/csi/server.py` | `NodeServicer.NodePublishVolume` |
| Start 3 to 10, in order | `src/csi/server.py` | `NodeServicer._publish` |
| Start 4: the paths that the pod names | `src/store.py` | `extract_store_paths` |
| Start 4 to 6: get the packages, make the roots | `src/nix/build.py` | `build_primary_package`, `build_pod_packages` |
| Start 5: the store server | `src/store_server.py` | `supervise_store_server` |
| Start 5: the caches of a node | `kubenix/config.nix`, `kubenix/nixOptions.nix` | `substituters` |
| Start 7: which way | `src/presentation.py` | `csi` |
| Start 7: the one-image way | `src/csi/composefs.py` | `build_image`, `mount` |
| Start 7: the other two ways | `src/volume.py` | `prepare_volume`, `mount_farm` |
| Start 8 | `src/volume.py` | `mount_volume` |
| Start 10 | `src/cache.py` | `copy_to_cache` |
| Failures | `src/csi/server.py`, `src/errors.py`, `src/events.py` | `csi_error_handler`, `CSIError`, `report_event` |
| End 2 | `src/csi/server.py` | `NodeServicer.NodeUnpublishVolume` |
| End 3 | `src/csi/cleanup.py` | `cleanup_stale_entries` |
| End 4 | `src/gc_task.py` | `gc_loop` |
