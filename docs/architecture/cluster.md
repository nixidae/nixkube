# The parts in the cluster

The other pages follow one pod. This page follows the parts around it. It starts
when Kubernetes adds a node, and ends when a new version of nixkube replaces the
old one. Between the two, store paths travel to the node, builds find a machine,
and the garbage collectors free the disks.
[How nixkube works](index.md) explains the words and has the map.

## Before the cluster

The settings of each pynixd are in the manifest. pynixd refuses a setting that it does not
know, and a pod with such a setting never starts. So the build of the manifest runs
`pynixd check-settings` on the settings of each pod: the cluster's pynixd, its builders, the
build pods and the store server of a node. When pynixd refuses one, the build fails, and
nothing reaches the cluster. `nixkube.checkPynixdSettings = false` turns this off.

## A node gets its first store

nixkube's own programs are store paths too. A new node has no store, so something
must bring the first paths. That is the work of an *init container*, a container
that runs before the main one.

```{graphviz} first-store.dot
```

1. **The kubelet starts the node pod.** The pod keeps its store on the disk of the
   node, in `/var/lib/nixkube`. A second start of the pod finds it there.
2. **The init container downloads nixkube's programs.** The manifest names their
   store path. The init container looks in its own image, then in the cluster's
   pynixd and in the public caches. When pynixd does not answer, it waits and tries
   again, five times at most.
3. **When the download fails, it copies the programs that its image has.** These are
   not exactly the wanted ones: they come from an older version, or hold one part
   more (nixidae/nixidae#2134). So a node also starts when pynixd and
   the public caches are away.
4. **The main container starts nixkube from the store.** Its image is empty.
5. **nixkube runs its parts**: the store server, the CSI driver, the NRI plugin
   and the garbage collector. It starts a part that stops again. When one part
   stops five times in a minute, the whole container restarts.
6. **The node pod says if it is Ready.** The CSI driver, the store server and the
   small image server for bundles must answer, and the programs must be the wanted
   ones. A node with the programs of the image still serves pods. It is not Ready
   until a new pod takes its place and the download works. "Not Ready" only stops
   the update of the other nodes.

The cluster's pynixd starts the same way. Its init container fills a persistent
volume, and pynixd runs from that volume and serves it. The init container looks in
the volume first: a new version that you pushed to pynixd is already there. Then it
looks in its image and in the public caches.

A pynixd with its [store in a bucket](https://nixidae.org/pynixd/guides/s3.html) also
looks in the bucket, which `nixkube.pynixd.bootSubstituters` names by default. When the
download fails, it does not copy the programs of its image, because they can be too old
for the bucket. The pod does not start, and the log of the init container names the
places where it looked.

## A path travels to a node

```{graphviz} path-to-node.dot
```

1. **The CSI driver or the NRI plugin asks the store server** on the same node. A
   path that the node has is ready at once.
2. **The store server asks the cluster's pynixd**, when there is one. It gives up
   after five seconds when it cannot connect. pynixd answers only for what it holds.
   It does not ask the public caches for the node.
3. **The store server asks the public caches**, `cache.nixos.org` and
   `nixkube.cachix.org`.
4. **It checks the signature.** A path from pynixd or from a cache must have a
   signature that the node trusts. Otherwise the server goes on to the next cache.
5. **The path stays on the node.** A GC root protects it while the pod exists.
6. **The node offers a copy of the closure to pynixd**, in the background. pynixd
   takes only paths with a signature that it trusts. A node never downloads from
   another node: every path goes through pynixd or a public cache.

When no cache has the path, the pod waits and nixkube writes an event. A store
path alone says nothing about how to build it, so the node cannot build it.

**Paths that the cluster built do not travel by default** (nixidae/nixidae#2098).
pynixd refuses a path that only a node signed. A node refuses a path that pynixd
built, or that you pushed with no signature, because pynixd does not sign. Two sorts
of paths do travel: those from the two public caches, whose keys both sides trust,
and those whose name comes from their own content.

These settings make pynixd sign, with the key that the nodes trust already:

```nix
{
  nixkube.pynixd = {
    # Sign what pynixd builds, and trust what the nodes signed.
    controller.nixConfig.settings.secret-key-files = "/etc/nix-key/nix_ed25519";
    # Sign also what a trusted client pushes.
    settings.sign_added_paths = true;
    adminKeys = [ "ssh-ed25519 AAAA… you@example" ];
  };
}
```

pynixd does not sign the paths that it has from before by itself. It signs such a
path when a trusted client sends the path again. `ekn kubeapply` and `ekn deploy` do
that for the paths that they need, when `ekn.assertCachedKeys` names the keys of the
nodes: [Push the store paths](https://nixidae.org/easykubenix/guides/apply.html#push-the-store-paths).

## A build gets to a machine

```{graphviz} build-placement.dot
```

**A flake or an expression in a volume** builds on the node of the pod. The node
does not send this build to pynixd.

**A build that a client sends to pynixd** goes to one of these places. The client is
you, your CI, or the NixOS controller (see the end of this page). pynixd compares the
places and picks one, as [Build pods](../build-pods.md) describes.

- *pynixd's own pod*, when a test at its start shows that the sandbox works there.
- *A builder pod.* pynixd keeps one for each system, and at most three in all. When
  a build waits and no builder pod of its system works, pynixd starts one. It does
  not start a second one because the first is busy. It connects to the pod over SSH,
  and replaces each pod after six hours.
- *A node builder*, a builder pod on every node, when you turn it on. It takes the place
  of the builder pods above, and build pods then get only what it cannot build.
  [A build runs on a node builder](node-builder.md) follows one build there.
- *A build pod*, for one build. The pod opens the connection to pynixd and shows a
  one-time password for this build. Its priority is below zero, so Kubernetes
  removes it when an ordinary pod needs the room. pynixd then builds again.
- *A machine that you added* in `nixkube.pynixd.settings`.

Builder pods and build pods have an empty image too. Their `/nix` comes from the
node pod, as for your own pods. So pynixd can start builds in the cluster only
where a node pod runs. A test container in the node pod finds out if the node
lets a build make its sandbox, and writes the answer as the label `nixkube/userns`.

## Keys and trust

A job makes two key pairs when you install nixkube, and keeps those that it made. It
marks them with the label `nixkube.nixidae.org/keys=init`. When a Secret with one of
these names is there without the label, the job changes nothing and fails.

| Key | Who has it | What it does |
| --- | --- | --- |
| The cluster's SSH key | The node pods, pynixd, the builder pods, the NixOS controller and its jobs | They log in to each other with it, and know each other by it. |
| The cluster's signing key | The node pods and pynixd | A node signs the paths that it copies to pynixd, and trusts this signature. |

With `nixkube.deploySecrets = false` there is no job, and you make three objects in
nixkube's namespace yourself:

| Object | Its keys |
| --- | --- |
| `Secret/ssh-key` | `id_ed25519`: a private key in the format of OpenSSH. `id_ed25519.pub`: its public key. |
| `ConfigMap/ssh-dynauth` | `authorized_keys`: the line of `id_ed25519.pub`. `ssh_known_hosts`: `*`, a space, and the same line. |
| `Secret/nix-key` | `nix_ed25519`: the output of `nix key generate-secret`. `nix_ed25519.pub`: what `nix key convert-secret-to-public` makes of it. |

pynixd knows two sorts of clients. An *untrusted* client can read, build, and add
paths that have a trusted signature. A *trusted* one can also add paths with no
signature. Your keys go in `nixkube.pynixd.authorizedKeys` (untrusted) or
`nixkube.pynixd.adminKeys` (trusted). So a person who pushes a package from their
own machine needs an admin key. pynixd does not trust the cluster's SSH key, until you
set `nixkube.pynixd.trustClusterKey`.

## Who deletes what

| What | Who deletes it | When |
| --- | --- | --- |
| The files and GC roots of one pod | The CSI driver or the NRI plugin | After the pod or the container ends |
| Paths in the node's store | The garbage collector in the node pod | Every 30 to 60 minutes: paths that came to the node more than one hour ago and that no GC root keeps |
| Paths in a store that the node shares with its host | The host | When the host is configured to. With `nixkube.hostStore.gc.enable`, the pynixd in the node pod does it. |
| Paths in pynixd's store | pynixd's collector | Never, until you allow it: [garbage collection in pynixd](https://nixidae.org/pynixd/guides/garbage-collection.html) |

Before the node's collector deletes, it offers the whole store of the node to
pynixd. It stops waiting for that copy when it takes too long, so a pynixd that is
down does not fill the disk of the node.

## A new version, or a restart

- **Pods that run keep their files.** The files are on the disk of the node, and
  the mounts do not belong to the node pod.
- **New pods wait or fail for a short time.** A pod with a volume waits. A container
  that uses NRI starts without `/nix`, and usually fails. The kubelet starts it again,
  except with `restartPolicy: Never`.
- **The update goes one node at a time.** The next node follows after the new node
  pod was Ready for one minute. A node that is not Ready stops the update.
- **pynixd has one pod**, unless you [run two](../guides/high-availability.md). While it
  restarts, the nodes use the public caches only. Build pods end with it, and their
  builds start again when a client asks again. A second pod makes the time short: it
  waits, and takes over when the first one stops.

## NixOS nodes

A NixOS host already has a Nix store. With `nixkube.hostStore.enable`, the node pod
uses that store and not one of its own. The first init container looks at the host
and puts a label on the node, and the label decides which of two DaemonSets serves
it. [The node's store](../node-store.md) has the rules for two servers on one store.

With `nixkube.nixosHost.enable`, the *NixOS controller* can change the NixOS
configuration of the nodes. It evaluates your configuration, builds it through
pynixd, and switches one node at a time, or more if you say so. A node that does not
come back after a switch goes back to its old configuration. After a change that
needs a reboot, it does so only when the host has nixkube's boot check.
[Update NixOS nodes](../guides/nixos-rollout.md) shows how to use it.

## Where in the code

The `src` directory is in `pkgs/nixkube`. `appstarter` is in
`pkgs/appstarter/src`, and `pynixd_nixkube` is in `pkgs/pynixd-nixkube`.

| Part | File | Definition |
| --- | --- | --- |
| The node pod | `kubenix/daemonset.nix` | `nodeDaemonSet` |
| The first store, and the copy from the image | `appstarter/seed.py` | `run` |
| The start from the store | `appstarter/start.py` | `run` |
| The parts of the node pod | `src/cli.py` | `async_main` |
| The restart of a part | `src/supervision.py` | `supervised` |
| Ready or not | `src/readiness.py` | `answer` |
| The store server | `src/store_server.py` | `supervise_store_server` |
| The caches of a node, and their order | `kubenix/config.nix` | `extra-substituters` |
| The request for a path | `src/nix/build.py` | `realise_store_paths` |
| The copy to pynixd | `src/cache.py` | `copy_to_cache` |
| pynixd's pod, and the template of a builder pod | `kubenix/pynixd.nix` | `StatefulSet.pynixd`, `PodTemplate.nixkube-builder` |
| pynixd's start | `pynixd_nixkube/central_main.py` | `_main` |
| Builder pods | `pynixd_nixkube/builder_manager.py` | `BuilderManager` |
| Build pods | `kubenix/build-pods.nix` | `template`, `store` |
| The test of the sandbox | `src/userns_probe.py` | `probe` |
| The keys | `src/init_keys.py` | `missing`, `foreign` |
| The node's garbage collector | `src/gc_task.py` | `gc_loop` |
| Which DaemonSet serves a node | `src/host_check.py` | `label_change` |
| The NixOS controller | `src/nixos_rollout.py` | `build_argv`, `NodePhase` |
