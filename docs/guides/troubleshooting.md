# A pod does not start

## Read the events

nixkube writes what it does as events on the pod:

```console
$ kubectl events --for pod/hello
```

| Reason | Meaning |
| --- | --- |
| `NixVolumeMount` | The volume is mounted. The message has the number of paths and the time. |
| `NixBuildSucceeded` | With NRI: the store paths of the container are on the node. |
| `NixBuildFailed`, `NixBuild` | With NRI and with CSI: a path is in no cache, or a flake or an expression does not build. With CSI, the event has the end of Nix's output. With NRI, it can lack that (nixidae/nixidae#2106): read the log of the node pod. |
| `NixMissingSubPath` | A mount of the volume has no `subPath: nix`. |
| `NixMissingNixMount` | No container mounts the volume at `/nix`. |
| `NixFarmSubPath` | A farm volume is mounted with a `subPath`. |
| `NixVolumeMountFailed` | The mount failed. The message says why. |
| `NixStorePathClosure`, `NixVerifyStorePaths`, `NixHardlinkClosure`, `NixInitDatabase`, `NixGCRootInstallation`, `NixResultLinkInstallation` | With CSI: nixkube could not prepare the volume. The message says which step failed. |

When the same reason comes again, the event counts up and keeps its first
message (nixidae/nixidae#2121). For a CSI volume, the kubelet's event
`FailedMount` has the newest one.

Some events are on nixkube's own pod on that node:

| Reason | Meaning |
| --- | --- |
| `NixInternalError` | nixkube refused or failed a request, and the message says why. With CSI, for example, a volume attribute has a wrong value, or the volume and the pod name no store path. |
| `NixKernelIncompatible` | NRI does not work on this kernel. |
| `NixKernelLimited` | A slower way is in use. |

```console
$ kubectl events --namespace nixkube
```

## `no such file or directory`

The container started without the path in its command.

1. **The pod uses NRI, and the runtime has NRI off.** nixkube then never sees
   the container, and there is no event. Try the same pod with a
   [CSI volume](csi.md): it needs no NRI.
2. **The node is new.** The kubelet starts the container again, and it works.
   See [A new node](nri.md).
3. **The path is for another architecture.** Name one path for each system.
4. **The runtime is a confidential one**, such as Contrast. NRI leaves these pods
   alone, and there is no event. See [Leave a container alone](nri.md).

## A mount or a build input is refused

| Message | What to do |
| --- | --- |
| `store mount source '...' is not a store path, /nix/store or under /nix/var/result` | In `PATH=SOURCE`, name a store path, `/nix/store`, or a path under `/nix/var/result`. For a file of the node, use a volume of Kubernetes. |
| `store mount source '...' resolves to '...'`, then `outside /nix/store` | The source is a link, or is behind a link, that leads out of the store. Name a source that is in the store itself. |
| `access to URI '...' is forbidden in restricted mode`, `access to absolute path '...' is forbidden in restricted mode` | A `nixExpr` or an input of a `flakeRef` uses something that it cannot. See [What an expression can use](csi.md#what-an-expression-can-use) and [What a flake can use](csi.md#what-a-flake-can-use). |
| `flake reference '...' is refused` | Name a flake on GitHub, GitLab or SourceHut, or a name of the registry. See [What a flake can use](csi.md#what-a-flake-can-use). |
| `store mount destination '...' must be an absolute path` | Begin `PATH` with `/`, and leave `..` out. |
| `store path '...' must not begin with '-'`, `flake reference '...' must not begin with '-'` | Correct the attribute of the CSI volume. |

## A request for store paths fails

A container that [asks for paths while it runs](nri.md) can fail in two places.

The container does not start, and its status has the reason:

| Message | What to do |
| --- | --- |
| `a container that asks for store paths needs a pod store` | Add the annotation `nixkube.nixidae.org/store-volume`. |
| `namespace '...' is not one the node lets ask for store paths` | Add the namespace to `nixkube.nri.storeRequests.namespaces`. |
| `the container names ... store paths outside its store's closure` | Add the path to `nixkube/pod`, or remove it from the command, the arguments and the environment. |

`nixkube-store-request` ends with status 1 and prints the reason. For a request
that reached nixkube, the log of the node pod has it too:

| Message | What to do |
| --- | --- |
| `No such file or directory` | The container has no socket. Look at the annotation `nixkube.nixidae.org/store-requests`: it must have the name of this container. |
| `Connection refused` | nixkube does not listen, for example while its pod on the node restarts. Try again. |
| `Permission denied` | Run the command as the user of the container. |
| `'...' is not a store path` | Name the store path itself, not a file in it. |
| `Failed to substitute ... requested paths` | See the next section. |
| `... past this container's limit of ...` | Raise `nixkube.nri.storeRequests.maxPaths` or `nixkube.nri.storeRequests.maxBytes`. |

## A path is in no cache

`NixBuildFailed` or `NixBuild` for a store path says that the node found it in no
cache, or found it with no signature that the node trusts. Ask the cache that the
nodes use whether it has the path:

```console
$ ekn assert-cached manifest.yaml --substituter ssh-ng://nix@pynixd.example.com:2222
```

Then set `ekn.cacheTo` and apply again.
[Where the paths come from](pod-store.md) explains it.

## No free build slot

`no free build slot` says that a build waited too long for its turn, and which limit
it met. The kubelet tries a CSI volume again.

- `namespace ... is at its 4-build limit`: the pods of one namespace run at most
  half of a node's `flakeRef` and `nixExpr` builds, so they cannot stop the
  mounts of the other namespaces. A build waits one minute.
- `the node is at its 8-build limit`: all namespaces together. Composefs images
  have a limit of their own, and wait `nixkube.nodeBuildTimeout`, 5 minutes by
  default.

When it occurs often for `flakeRef` or `nixExpr`, build in CI and give the pods
[store paths](pod-store.md). `nixkube.nodeBuilds` sets the limits.

## A build waits for a node

`waits for a node` in the output of a build says that nodes could run it, but none of
them takes a build now. The rest of the line says why. Most often each of these nodes is
cordoned or not Ready:

```console
$ kubectl get nodes
$ kubectl uncordon NODE
```

The build starts by itself when a node takes builds again. [Restart or remove a
node](../node-builders.md#restart-or-remove-a-node) says what a cordon and a drain do to
builds.

## The job `init` fails

`not made by nixkube, or by a version from before the label` in the log of the job
says that a Secret with the name of one of the cluster's keys was there first.
Every node trusts these keys, so nixkube does not take one that it did not make.

```console
$ kubectl logs --namespace nixkube job/init
```

The log has two commands. The first keeps the keys and labels them: use it once on
a cluster from before this label. The second deletes them, and nixkube makes new
ones. Then deploy again.

## The node pods restart again and again

`the kubelet at ... did not say where the container runtime listens` in the log of a
node pod says that nixkube cannot find the container runtime. This is normal on a
Kubernetes before 1.33. Name the socket in your deployment:

```nix
nixkube.node.criSocket = "/run/containerd/containerd.sock";
```

For CRI-O, it is `/run/crio/crio.sock`. Some distributions have the socket in another
place.

## An init container ends with status 2

`which this appstarter does not read: the image is older than the module that deployed it`
in the log of the container `appstarter-init` says that `nixkube.images.nix` names an image
from before your version of nixkube. Remove your own value, or name a newer image.

## Look at the node

nixkube runs as a DaemonSet. Find its pod on the node of your pod, and read the
log:

```console
$ kubectl get pods --namespace nixkube --output wide \
    --selector app.kubernetes.io/component=node
$ kubectl logs --namespace nixkube nix-node-abcde
```

`nixkube.loggingConfig` changes the log level. [Logs](../logging.md) lists the parts that
you can set, and shows how to find the lines of one container.

nixkube also labels the nodes:

```console
$ kubectl get nodes --label-columns nixkube/host,nixkube/userns
```

The pods of the DaemonSet serve Prometheus metrics on port 9099. Useful ones:

| Metric | Shows |
| --- | --- |
| `nixkube_volume_mounts_total{result="error"}` | Volumes that failed after their packages were on the node. |
| `nixkube_nix_builds_total{result!="ok"}` | Downloads and builds that failed or took too long, with CSI and with NRI. |
| `nixkube_volume_prepare_duration_seconds` | How long a pod waits for its store. |
| `nixkube_store_filesystem_available_bytes` | Free space on the disk of the store. |
| `nixkube_composefs_available` | 0 when the kernel cannot use the fastest way. |
| `nixkube_gc_last_success_timestamp_seconds` | When the garbage collector last finished. |
