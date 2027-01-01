# Changelog

What changes for a person who runs nixkube.

## Not released

- **Objects can keep store paths** in the cluster's pynixd: a `PynixdGCRoot` names them, and no collection deletes
  them or what they need. Name the namespaces that may do this with `nixkube.pynixd.gcRoots.namespaces`.
  [Keep store paths with an object](guides/gc-roots.md) explains it.
- **Build pods** take a waiting build when each node is short of disk for 10 minutes, or its node builder
  sends no figures. Before, only a node without memory counted. A node that has memory again and is only busy sends no more builds to pods.
- **NixOSRollout** writes a node's new system to the disk before the node's profile and boot entry name it,
  and again after the activation. When the first write fails, the switch stops and the node does not change.
- pynixd's pods build only in Nix's sandbox. No client can turn it off, not even one with a key in
  `nixkube.pynixd.adminKeys`: pynixd refuses a derivation with `__noChroot`, and ignores a client's
  `sandbox`, `sandbox-paths` and `post-build-hook` for a build in a pod. It also refuses each machine that
  such a client names in Nix's `builders` setting. If you set `sandbox = false` or
  `relaxed` for a pod, the manifest does not build, and the error says how to allow it on purpose.
- The build of your manifest asks pynixd whether it takes the settings that each pod gets, and fails when
  it does not. The error names the workload, the setting and the nixkube option. Before, the pod restarted for ever.
  The check runs pynixd on the machine that builds the manifest: turn it off with
  `nixkube.checkPynixdSettings = false`. A command that builds nothing does not check, such as
  `ekn kubeapply --no-cache-push`.
- **Node builders** (`nixkube.nodeBuilders`) leave more to your pods. Their builds get only the
  processor time that the node leaves idle, and they make room in memory before other programs are swapped out. While builds run, its pod holds
  the node's `vm.swappiness` at 1 and the multi-generational LRU off. The node gets its own values back after
  the builds, also when the builder is killed. Give the store
  [a volume of its own](node-builders.md#a-volume-for-the-store) with `nixkube.nodeBuilders.volume`, and builds
  also give way on the disk, and cannot fill the node's disk.
  The builder's container has only the Linux capabilities that it needs, and what it saves about the
  node cannot fill the node's memory. What concerns the whole node is with a second small
  container of its pod, `node-memory`, which runs no build.
- **Node builders can build into the store of a NixOS host**, with `nixkube.nodeBuilders.hostStore.enable`. A node then
  holds each path once, and builds can use KVM. The builder is privileged for that, so read
  [what the host then trusts](architecture/trust.md#a-node-builder-on-the-hosts-store) first. It is off by default.
- **Try a new node before it gets ordinary builds.** A node with the label `nixkube.nixidae.org/reserved=true` gets
  no build pod, and in its node builder only the builds that
  [ask for that node](node-builders.md#try-a-new-node-first).
- **Run fewer builds on one node.** The label `nixkube.nixidae.org/max-builds=2` on a node lowers
  `nixkube.nodeBuilders.maxJobs` [for that node](node-builders.md#fewer-builds-on-one-node), at once and with no deploy.
- The old name nix-csi is gone from what you write:
  - **CSI driver:** write `driver: nixkube` for `nix.csi.store`, and replace each
    pod that uses the old name **before you update**. The kubelet cannot unmount a
    volume of a driver that is gone, so such a pod stays in `Terminating`.
  - **Options:** write `nixkube` for `nix-csi`. Delete each line that sets
    `nixkube.node.compat`, also to `false`.
  - **Release file:** `nixkube-deployment.yaml`, not `nix-csi-deployment.yaml`.
- A node keeps nixkube's state under the new name too:
  - `/nix/var/nix-csi` is `/nix/var/nixkube`, and `/nix/var/nix/gcroots/nix-csi`
    is `/nix/var/nix/gcroots/nixkube`. The node pod moves them when it starts.
    Pods continue to run, and you do nothing. If the move fails, the node pod
    does not start, and its log says why. While Nix collects garbage on the node,
    the move waits, and the node pod can restart until the collection ends.
  - **Nodes with a store of nixkube's own**, which is each node that does not share
    the store of its host (`nixkube.hostStore.enable`): the default of
    `nixkube.hostMountPath` is `/var/lib/nixkube`. **To keep the store of these
    nodes, set `nixkube.hostMountPath = "/var/lib/nix-csi"`.** With the new path,
    each node downloads its store again, and nothing deletes the old one. After
    the update, cordon and restart each node, and delete `/var/lib/nix-csi` on
    it. Do not delete it before the restart: pods still read from it. A pod with
    a farm volume stays in `Terminating` until the restart.
  - **With `nixkube.hostStore.enable`:** the socket of nixkube's store server is
    `/nix/var/nixkube/daemon-socket/socket`. Change the `hostPath` of a workload
    that mounts its directory, **after you update nixkube**. A pod that already runs
    keeps the socket. But when a pod with the new path starts on a node before
    nixkube's update, the pods with the old path lose it: replace them.
  - **The cluster's pynixd:** its home directory is `/data/var/nixkube/root`.
    Change each `mountPath` in `nixkube.pynixd.extraVolumeMounts` that names
    `/data/var/nix-csi`. That directory holds only caches, and you can delete it.
  - **To go back to an older version:** pods that run keep their files. But the
    old version does not find their state, so it does not clean up after them,
    and a pod with a farm volume stays in `Terminating`. Replace these pods, and
    each pod that mounts the directory of the socket, after each change of the
    version. The next update moves what the old version wrote, and cleans up the
    rest. It does not when `nixkube.hostMountPath` changes between the two.
- New: `nixkube.pynixd.replicas = 2` runs a second pynixd that takes over when the first
  one stops. It needs a bucket and a PostgreSQL database:
  [Run two pynixd](guides/high-availability.md).
- The settings of pynixd are part of its pod, as the annotation `nixkube/pynixd-config`.
  So a pod of the old version that restarts during an update reads the settings of its own
  version, and the update can finish.
  - Everyone who can read the pods can read the settings. nixkube refuses a password in
    the `conninfo` of a store: use `passfile=` or `PGPASSFILE`.
  - `ConfigMap/pynixd-config` is gone. **From a version before 26 December 2026, update in
    two steps.** First deploy
    [this version](https://github.com/nixidae/nixkube/tree/8ef48bbf6903f531c32a90ff22e2f930aaff3c6c),
    the last one with the ConfigMap, and wait until the new pynixd runs. Without this step,
    a pod of the old version that restarts during the update does not start again, and
    the update stops there.
- A pynixd with its store in a bucket does not start when its database did not write that
  bucket, for example after somebody made the bucket again:
  [the whole store in a bucket](https://nixidae.org/pynixd/guides/s3.html#the-whole-store-in-a-bucket).
- The init container of pynixd has the `nixkube.pynixd.extraVolumeMounts` too, so it can
  read a bucket that needs a key. Delete `bootSubstituters = [ ]` if you set it for that.
- `nixkube.images.nix` must be as new as your nixkube. An image that is too old for a
  setting now stops the pod with an error that names it, and does not ignore the setting.
- New: [a builder on every node](node-builders.md), with
  `nixkube.nodeBuilders.enable`. A build starts there without a new pod, and none
  starts on a node that is cordoned. A `NixOSRollout` waits up to 10 minutes for the
  builds of a node before it restarts it (`nixkube.nodeBuilders.nodeDrainSeconds`).
- New: `nixkube.buildPods.limitMemory` makes the memory request of a build pod its
  limit, and `nixkube.buildPods.lastResort` gives a build to a pod only when no other
  builder can build it. Both are on with node builders.
- A build waits while each node that fits its build pod is cordoned or not Ready, and
  starts when one is back. Before, it failed, or stayed stuck when the node was back.
- `kubectl drain --ignore-daemonsets --delete-emptydir-data` evicts build pods. Before,
  it also needed `--force`. Cluster Autoscaler may remove a node with a build pod. The
  build starts again, and this counts as no failure.
- A build no longer waits because each builder that can take it is busy with other work.
  To keep builds off a busy builder, set `ranking.min_schedule_score = 0` in the settings
  of pynixd.
- With `builder-max = 0`, central starts no probe pod on the nodes.
- With `builder-max = 0`, which node builders set, a build fails when each open builder failed it, for example with
  a full disk. Before, its client waited with no end. A build also fails when it comes before the first builder
  registers: after an install, and for some seconds after the update to this version. Start it again then.
- New: the annotation `nixkube.nixidae.org/delegate-cgroup` gives a container without
  privilege its own cgroup to write.
- New: a container can [ask for store paths while it runs](guides/nri.md). It is
  off until `nixkube.nri.storeRequests.namespaces` names a namespace.
- NRI leaves pods of confidential runtimes alone, such as Contrast and Kata with
  SEV-SNP or TDX. Before, such a pod failed. `nixkube.nri.excludeRuntimeHandlers`
  has the names of the runtimes.
- An annotation `PATH=SOURCE` takes only a source in the store or under
  `/nix/var/result`, or `/nix/store` itself, which is the store of the container. It
  mounts the source read-only. With another source, the container does not start.
- **Label the keys of a cluster that exists before you update it, once:**

  ```console
  $ kubectl --namespace nixkube label secret/ssh-key configmap/ssh-dynauth \
      secret/nix-key nixkube.nixidae.org/keys=init
  ```

  The job `init` makes these keys, and now refuses the ones without its label: they
  can be from somewhere else. Without this step the job fails and names the command.
  Your pods continue to run, with the keys that are there.
- The job `init` also works on a cluster where nixkube runs already and no cache has
  the paths of its image.
- `nixkube.deploySecrets = false` now does what it says: there is no job `init`, and
  you make `Secret/ssh-key`, `ConfigMap/ssh-dynauth` and `Secret/nix-key`. Before
  this version the option did nothing.
- A CSI volume whose store path or `flakeRef` begins with `-` is refused.
- A `flakeRef` is on GitHub, GitLab or SourceHut, or a name of the flake registry, and
  so is [each input of the flake](guides/csi.md#what-a-flake-can-use). A directory of
  the node, `https://...` and `git+https://...` are refused.
- A `nixExpr` downloads only from GitHub, GitLab and SourceHut.
  `builtins.readFile` on a file of the node is refused, and `builtins.getEnv`
  gives an empty string. Write
  [`fetchTree`](guides/csi.md#what-an-expression-can-use) for
  `fetchTarball "https://..."`.
- A node runs at most 8 builds of a `flakeRef` or a `nixExpr` at the same time, and
  at most 8 builds of a composefs image. The others wait. The pods of one namespace
  run at most 4 of the first 8: `nixkube.nodeBuilds` sets both numbers.
- The node pods and the builder pods have fewer rights in the cluster. The node pods
  have a ServiceAccount of their own, `nixkube-node`. If you gave the account
  `nixkube` more rights for them, give those to `nixkube-node`.
- **nixkube needs Kubernetes 1.33.** On 1.30 to 1.32, set `nixkube.node.criSocket`
  before you update. Without it, the node pods restart again and again, and no pod
  gets a store. nixkube does not work on a version before 1.30.
- pynixd refuses a setting that it does not know, and its pod then does
  not start. Look for misspelt names in `nixkube.pynixd.settings`,
  `nixkube.pynixd.controller.settings`, `nixkube.pynixd.builder.settings`, `nixkube.nodeBuilders.settings`,
  `nixkube.node.pynixd.settings` and `nixkube.buildPods.podSettings` before you update.
  `allow_unknown_settings = true` on the first level skips them with a warning.
  If you pin pynixd by itself, update nixkube first or together with it: an older nixkube
  writes `builder-max` and other settings of its own into the file of pynixd.
- The controllers of `NixOSRollout` and `NixKubeBundle` write JSON, as the node pods do, and
  take their levels from [`nixkube.loggingConfig`](logging.md).
- `nixkube.nixConfig.extraOptions` reaches each `nix.conf`. Before, it had no effect: look at
  what yours says before you update.
- Two modules can each set a part of `nixkube.nodeBuilders.settings`. Before, one of them
  won with no message. Two lists for one setting are joined, and two different values for one
  setting are an error.
- `nixkube.cache` is `nixkube.pynixd`. The old name works, with a warning.
- `nixkube.pynixd.builder.daemon` is gone. A builder runs no Nix daemon, and
  needs `nixkube.buildPods.enable` for its sandbox.
- `nixkube.node.storeServer = "pynixd"` is refused. Use `pynixd-daemonless` or
  `nix-daemon`.
- **A NixOS rollout no longer halts on a node that has just booted.** Its switch or boot Job waits for pynixd to
  answer before it copies the new system, for `nixkube.nixosHost.storeWaitSeconds` at most. Before, one failed name
  lookup halted the rollout.

## 0.5.0, 2026-03-06

This version has no release tag.

- New: [NRI](guides/nri.md). An annotation or a store path in the command gives
  a container its store, with no volume.
- New: `nixkube.systems` chooses the architectures.
- The project's name is nixkube. It was nix-csi. To update:
  - **Options:** `nix-csi` is `nixkube`. This version accepts the old name,
    with a warning.
  - **Namespace:** the default is `nixkube`, not `nix-csi`.
  - **CSI driver:** the name is `nixkube`. In this version,
    `nixkube.node.compat` keeps the old name `nix.csi.store` too, and it is on by
    default.
  - **Annotations:** `nix-csi/...` is `nixkube/...`.
- A read-only CSI volume is read-only. Before, a container could write to it.
- Paths are signed before a node copies them to the cache.
