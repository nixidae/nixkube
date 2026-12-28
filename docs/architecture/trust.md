# What nixkube trusts

nixkube runs as root on every node. This page says what that means: who can use it, what
it can do, and which paths it accepts. It describes the current version. A cluster has
the rights below after you deploy that version.

## Who can do what

| A person who can | Can also |
| --- | --- |
| create a pod in any namespace | choose store paths that the node downloads, and with a volume of CSI a flake or an expression that the node evaluates and builds |
| create a pod or a Job in nixkube's namespace | become root on a node, and use the cluster's keys |
| read Secrets in nixkube's namespace | log in to pynixd as a node does, and sign paths that every node accepts |
| read pods in nixkube's namespace | read the settings of pynixd and of the node builders, which are annotations of their pods |
| create or change a `NixOSRollout`, with `nixkube.nixosHost.enable` | choose what the NixOS nodes run, as root |
| log in to pynixd with a key of `nixkube.pynixd.adminKeys` | add any path without a signature |
| log in to pynixd with a key of `nixkube.pynixd.authorizedKeys` | read its store, build, and add signed paths |
| reach port 8080 of pynixd's pod | read its store: the port serves it as a binary cache, by default with no login |

So put no secret in `nixkube.pynixd.controller.settings` or `nixkube.nodeBuilders.settings`.
Name a file there, and mount a Secret.

Treat nixkube's namespace as you treat `kube-system`, and give the right on
`nixosrollouts` only to the administrators of the nodes.

No setting of nixkube names the namespaces that may use it. When only some may, refuse
volumes of the driver `nixkube` and the annotations of nixkube elsewhere, with an
admission policy of Kubernetes.

## What a pod can make a node do

- **Download a store path.** The node takes it only with a signature that it trusts.
- **Evaluate an expression** (`nixExpr`). The evaluation reads no file of the node. It
  fetches only from GitHub, GitLab and SourceHut.
- **Evaluate and build a flake** (`flakeRef`). The flake and each of its inputs come from
  GitHub, GitLab or SourceHut, or from a name of the flake registry. It reads no file of
  the node. [What a flake can use](../guides/csi.md#what-a-flake-can-use) has the rules.
- **Build.** The build runs in Nix's sandbox. It cannot read files of the node, such as
  its keys, and it cannot read the token of nixkube's account.

These are the limits of that:

- `nixkube.nodeBuilds` limits how many flakes and expressions one namespace runs at a
  time on a node. It limits turns, and not the processor or the memory of each.
- The contents of a store are no secret: a pod can ask for each path whose name it
  knows, and pynixd serves its store to the cluster. Do not put a secret in a store path.
- A build on a [node builder](node-builder.md) sees the processes of that pod in `/proc`. On the host's store it sees
  only its own.
- The protection of the node's files is the sandbox. In each pod where pynixd builds, no
  client can turn it off, not even an administrator's: pynixd's setting `enforce_sandbox`
  is on. A manifest that sets `sandbox = false` or `relaxed` for such a pod does not build.
  With `nixkube.node.storeServer = "nix-daemon"`, Nix's daemon builds on the nodes, and
  the protection ends when you set `sandbox = false` in their Nix configuration.

## What the node pod can do

The node pod is privileged, because it mounts file systems for other pods. It has:

| It has | It needs it to |
| --- | --- |
| the node's `/`, at `/host` | reach the host's configuration of the container runtime, and mount into containers |
| `/var/lib/kubelet` | mount the volumes where the kubelet expects them |
| the sockets of the kubelet and of NRI | register the CSI driver and the NRI plugin |
| the mount namespaces of other containers | put `/nix` in a container that the runtime makes |
| the processes of the host, only with `nixkube.hostStore.enable` | share a store with the host's Nix |
| the cluster's SSH key and signing key | read from pynixd, and sign what it copies there |

Whoever controls the node pod controls the node. With the keys, they also reach
pynixd, but only as an untrusted client, until you set `nixkube.pynixd.trustClusterKey`.

The first init container of pynixd's own pod is privileged too, to fill its store.

## A node builder on the host's store

With `nixkube.nodeBuilders.hostStore.enable`, [the node builder](../node-builders.md#the-store-of-the-host) is privileged
and writes the store of the node's host. Two things change:

- **The sandbox is the only wall around a build.** A build that escapes from it is root on the node. On a control-plane
  node, that is the whole cluster. The container mounts only `/nix` of the host, but that is no wall: a privileged
  container can reach the rest.
- **The host accepts paths with no signature.** What pynixd's central sends to the builder, and what a build there makes, is
  valid in the host's store. So the host trusts central, everybody with a key of `nixkube.pynixd.adminKeys`, and **each
  machine on which central builds**: build pods, cloud builders, and other builders that you configure. A client with a key of
  `nixkube.pynixd.authorizedKeys` still cannot add an unsigned path.

pynixd refuses each build there that would run outside the sandbox, or that would see the processes of the container. The
manifest does not build when you set `enforce_sandbox = false` for these builders, for central or for the build pods, or
`require_own_proc = false` or `gc_elsewhere = false` for these builders. A node whose host counts the user ids of builds
from another `start-id` gets no such builder.

## The rights in Kubernetes

The node pods build for everybody, so their account has few rights. It cannot ask
Kubernetes for a Secret. The two keys are files in the pod.

| Right of `nixkube-node`, in all namespaces | Reason |
| --- | --- |
| read pods | to find the annotations of the pod that it serves |
| read `NixKubeBundle` | to find the store path behind a key |
| read `nodes/configz` | to find the socket of the container runtime |
| read and change nodes | to label what a node can do. An admission policy refuses a change of another node. |
| write events | to tell you why a pod waits |

pynixd's account, `nixkube`, has more. It reads and changes nodes, to label them, in the
whole cluster. In nixkube's own namespace it reads and writes Secrets, makes and deletes Jobs,
and makes and deletes pods, for the builders. Pods that run builds have no token, or an
account of their own:

- Builder pods and build pods have no token. The controller of a
  [runner pod](../build-pods.md) can read pods and their logs in the namespace.
- A node builder can list the pods of the namespace and change their size. A second
  container of its pod, which runs no build, can also free page cache of the node's pods, and
  [change how the node swaps](node-builder.md#who-holds-the-memory-of-a-node).
  The builder's own container drops every Linux capability but seven, or is privileged
  [on the host's store](#a-node-builder-on-the-hosts-store). The second one has none.

Two controllers have accounts of their own. The one of `NixKubeBundle` reads pods and the
objects that make pods, in all namespaces. The one of `NixOSRollout` cordons nodes and
evicts pods, and makes privileged Jobs in nixkube's namespace.

## Signatures

A node accepts a path that one of these keys signed, or whose name comes from its own
content:

- `cache.nixos.org-1`, the public cache of Nix
- `nixkube.cachix.org-1`, nixkube's own cache
- the cluster's signing key
- each key that you add in `trusted-public-keys` of `nixkube.nixConfig.settings` or of
  pynixd's configuration

Whoever holds one of these keys chooses what runs in your pods. Remove a cache that you
do not use from both `substituters` and `trusted-public-keys`.

## The keys

[Keys and trust](cluster.md#keys-and-trust) says who has the two keys of the cluster. They
are in `Secret/ssh-key` and `Secret/nix-key` in nixkube's namespace.

**Nothing rotates them.** The job `init` makes a key when it is not there, and keeps it
after that. Kubernetes stores them as any Secret: encrypt Secrets in etcd when a copy of
etcd leaves your control.
