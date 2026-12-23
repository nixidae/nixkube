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
| `NixDeprecatedDriverName` | The volume uses the old driver name `nix.csi.store`. |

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

## A path is in no cache

`NixBuildFailed` or `NixBuild` for a store path says that the node found it in no
cache, or found it with no signature that the node trusts. Ask the cache that the
nodes use whether it has the path:

```console
$ ekn assert-cached manifest.yaml --substituter ssh-ng://nix@pynixd.example.com:2222
```

Then set `ekn.cacheTo` and apply again.
[Where the paths come from](pod-store.md) explains it.

## Look at the node

nixkube runs as a DaemonSet. Find its pod on the node of your pod, and read the
log:

```console
$ kubectl get pods --namespace nixkube --output wide \
    --selector app.kubernetes.io/component=node
$ kubectl logs --namespace nixkube nix-node-abcde
```

`nixkube.loggingConfig` changes the log level.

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
