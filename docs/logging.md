# Logs

The pods of nixkube write their log to their output, one JSON object on each line.
The field `logger` names the part that wrote the line. `nixkube.loggingConfig` sets the
format and the level of each part:

```nix
nixkube.loggingConfig.loggers = {
  "nixkube.nri".level = "DEBUG";
  "nixkube.csi.composefs".level = "DEBUG";
};
```

A name covers all names below it, so `nixkube.nri` sets `nixkube.nri.mount` too. A
longer name wins over a shorter one. `nixkube` is at `INFO` by default. Everything
that is not in `loggers`, such as the Kubernetes client, has the level of
`nixkube.loggingConfig.root`, which is `WARNING`.

## Which pods read it

The pods of the node DaemonSet read `nixkube.loggingConfig`, and so do the controllers of
`NixOSRollout` and `NixKubeBundle`. A change restarts these pods. The pods that run pynixd
have a setting of their own:

| Pod | Level | Format |
| --- | --- | --- |
| pynixd's central | `log_level` in `nixkube.pynixd.controller.settings` | JSON, with no `logger` |
| Builder pods | `log_level` in `nixkube.pynixd.builder.settings` | JSON, with no `logger` |
| Node builders | `log_level` in `nixkube.nodeBuilders.settings`, else that of the builder pods | JSON, with no `logger` |
| Build pods | `log_level` in `nixkube.buildPods.podSettings` | that of pynixd |

The level of pynixd is `WARNING` by default. `log_level` in `nixkube.pynixd.settings` sets
it for the central, the builder pods and the node builders together.

## The loggers of the controllers

| Logger | What it writes about |
| --- | --- |
| `nixkube.nixos_rollout` | Each update of a node by a `NixOSRollout`. |
| `nixkube.bundles` | The objects that use a `NixKubeBundle`. |

## The loggers of a node

A volume of CSI:

| Logger | What it writes about |
| --- | --- |
| `nixkube.csi` | Old volumes that it removes. |
| `nixkube.csi.serve` | The start of the CSI server. |
| `nixkube.csi.nodepublishvolume` | Each mount of a volume. |
| `nixkube.csi.nodeunpublishvolume` | Each unmount of a volume. |
| `nixkube.csi.sweep` | The search for volumes that no pod uses. |
| `nixkube.csi.composefs` | Volumes that are one composefs mount. |

A container with NRI:

| Logger | What it writes about |
| --- | --- |
| `nixkube.nri.serve` | The connection to the container runtime. |
| `nixkube.nri.init` | The start of the plugin. |
| `nixkube.nri.synchronize` | The containers that ran before the plugin started. |
| `nixkube.nri.createcontainer` | Each container that starts. |
| `nixkube.nri.statechange` | Each container that stops or goes away. |
| `nixkube.nri.buildtask` | The downloads and builds for one container. The field `container_id` names it. |
| `nixkube.nri.builds` | Builds that it stops, because their container is gone. |
| `nixkube.nri.mount` | The mounts in a container. |
| `nixkube.nri.zmq` | The hook in the container that waits for its packages. |
| `nixkube.nri.cleanup` | Old volumes that it removes. |
| `nixkube.nri.cgroup` | The node's own memory settings, written back after a [node builder](node-builders.md) that was killed. |
| `nixkube.nri.registry` | The image registry of the node, for [bundles](bundles.md). |
| `nixkube.nri.storerequests` | Containers that ask for more store paths. |
| `nixkube.nri.runner_label` | The label for nodes that can run runner build pods. |

The node and its store:

| Logger | What it writes about |
| --- | --- |
| `nixkube` | The start of the program, and its settings. |
| `nixkube.startup` | The preparation of the pod. |
| `nixkube.migrate` | State with names of an older version. |
| `nixkube.retire` | A separate store that the node no longer needs. |
| `nixkube.supervision` | A part that failed and starts again. |
| `nixkube.readiness` | Why the pod is not ready. |
| `nixkube.nix` | Downloads, builds and checks of store paths. |
| `nixkube.store_server` | The store server's process. |
| `nixkube.store_server.nix` | What the store server itself writes. `WARNING` by default. |
| `nixkube.cache` | Copies to pynixd. |
| `nixkube.gc` | The garbage collector. |
| `nixkube.volume` | The mounts of a volume. |
| `nixkube.hardlinks` | Store paths that it links into a volume. |
| `nixkube.mountattr` | A kernel that cannot make a mount read-only. |
| `nixkube.mountbudget` | A limit of mounts that it cannot read. |
| `nixkube.build_pods` | The seccomp profile of [build pods](build-pods.md). |
| `nixkube.cri` | Which socket of the container runtime it found. |
| `nixkube.events` | Kubernetes events that it writes. |
| `nixkube.subprocessing` | Programs that it runs, and their output. |
| `nixkube.metrics` | The metrics server. |
| `nixkube.tracing` | OpenTelemetry. |

## Find one container

Set the parts that it passes to `DEBUG`, and select its lines by `container_id`:

```console
$ kubectl logs --namespace nixkube nix-node-abcde | jq --raw-input \
    'fromjson? | select(.container_id // "" | startswith("3fa9c1"))'
```
