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
| `NixBuildFailed`, `NixBuild` | With NRI and with CSI: a path is in no cache, or a flake or an expression does not build. The event has the end of Nix's output. |
| `NixMissingSubPath` | A mount of the volume has no `subPath: nix`. |
| `NixMissingNixMount` | No container mounts the volume at `/nix`. |
| `NixFarmSubPath` | A farm volume is mounted with a `subPath`. |
| `NixVolumeMountFailed` | The mount failed. The message says why. |
| `NixDeprecatedDriverName` | The volume uses the old driver name `nix.csi.store`. |

An event about the node itself is on nixkube's own pod: `NixKernelIncompatible`
(NRI does not work on this kernel) and `NixKernelLimited` (a slower way is in
use).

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

`NixBuildFailed` or `NixBuild` for a store path says that no cache has it. Ask
the cache that the nodes use:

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
| `nixkube_volume_mounts_total{result="error"}` | Volumes that failed. |
| `nixkube_volume_prepare_duration_seconds` | How long a pod waits for its store. |
| `nixkube_store_filesystem_available_bytes` | Free space on the disk of the store. |
| `nixkube_composefs_available` | 0 when the kernel cannot use the fastest way. |
| `nixkube_gc_last_success_timestamp_seconds` | When the garbage collector last finished. |
