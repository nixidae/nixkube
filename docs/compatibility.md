# Compatibility

This page lists what nixkube needs from a node and a cluster, and what it
does when a node does not have it.

nixkube detects most of this at run time. It does not ask the operator to
declare what the cluster supports. A probe tests the feature on each node.
The result is a node label, a Kubernetes event or a metric, and nixkube takes
a fallback where one exists. Options exist only where nixkube cannot detect
the answer, or where the operator chooses between two working routes.

"Required" means the part named does not work without it. "Fallback" names
what nixkube does instead and what selects it.

## Kernel: the mount API

| needs | Linux | used by | without it |
| --- | --- | --- | --- |
| `open_tree`, `move_mount` | 5.2 | NRI: every mount into a container | Required. The NRI plugin does not start, event `NixKernelIncompatible`. CSI does not need them, but it stops too: the plugin's failure ends nixkube's process on the node (nixidae/nixidae#2102). |
| `fsopen`, `fsconfig`, `fsmount` for an overlay | 6.5 (the code's claim) | NRI: a writable `/nix` (`nixkube/pod-rw`) | Fallback: NRI serves read-only only, event `NixKernelLimited`. A writable request fails. |
| `mount_setattr` with `MOUNT_ATTR_RDONLY` | 5.12 | NRI: the bind farm (the default NRI route) | Fallback: the NRI plugin probes it at start and serves hardlink trees, event `NixKernelLimited`. A host-store node has only the farm, so there the plugin does not start, event `NixKernelIncompatible`, and CSI stops too (nixidae/nixidae#2102). nixkube never remounts a farm: a remount would leave the binds writable into the node's store. |
| `mount_setattr` with `MOUNT_ATTR_RDONLY` | 5.12 | CSI: a read-only bind | Fallback: `MS_BIND\|MS_REMOUNT\|MS_RDONLY`. |
| `MOUNT_ATTR_IDMAP` | 5.12, per filesystem | NRI: a writable `/nix` in a pod with `hostUsers: false` | Optional. The kernel refuses to idmap an overlay, so nixkube idmaps the lower layer and chowns the upper directory. |
| recursive bind (`MS_REC`) | any | CSI, NRI | Required. Without it a pod sees none of the store paths (measured: 0 of 3 readable). |
| `setns` into a container's mount namespace | any | NRI | Required. A sandboxed runtime (gVisor) does not have one; see the runtimes. |

nixkube calls these syscalls by number (428 to 432, 442). x86_64 and
aarch64 share these numbers.

## Kernel: filesystems

| needs | Linux | used by | without it |
| --- | --- | --- | --- |
| EROFS, overlayfs data-only lower layers (`lowerdir=A::B`), `metacopy`, `redirect_dir` | 6.5 | composefs presentation, CSI and NRI | Fallback, by a probe before the first volume. CSI uses a hardlink tree, or refuses on a host-store node. NRI uses the bind farm. Metric `nixkube_composefs_available`. Off by hand: `nixkube.csi.composefs`, `nixkube.nri.composefs`. |
| EROFS mounted from a file | 6.12 | composefs | Fallback: a read-only loop device. |
| hard links on the store's filesystem | any | CSI hardlink tree | A host-store (NixOS) node cannot link out of the host's store (`EXDEV`). CSI refuses there; NRI uses composefs or the farm. |
| overlayfs | any | CSI: a writable volume | Required for a writable CSI volume. |
| tmpfs | any | CSI farm | Required for the farm. |

Kernels known to have no EROFS: Talos 1.11 to 1.13, GKE COS 125 and 129.
nixkube uses the fallbacks there.

## Kernel: limits

| limit | used by | without room |
| --- | --- | --- |
| `fs.mount-max` (default 100,000 per mount namespace) | the bind farm: one mount per store path | Fallback: above 90 % of the budget, a farm becomes a hardlink tree. A host-store node refuses. If the sysctl cannot be read, nixkube counts 100,000. CSI farms share one namespace: with closures of about 2,400 paths, about 40 fit. An NRI farm has a namespace of its own. |
| disk | the hardlink tree: one directory entry per file | No check. 375,582 files took about 8 s. The composefs image is stored once per closure. |
| a build pod's ephemeral storage | build outputs | The kubelet evicts the pod. The inputs do not count; the outputs and Nix's 8 MiB `reserved` file do. |

## Build pods: the sandbox

These apply only with `nixkube.buildPods.enable`.

| needs | without it |
| --- | --- |
| Unprivileged user namespaces in a pod | Fallback, by node label. The DaemonSet's `userns-probe` makes the sandbox's namespaces with the sandbox container's security context. It labels the node `nixkube/userns=true` or `false`, with the error in the annotation `nixkube/userns-error`. A node labelled `false` takes the runner template (`nixkube.buildPods.runner`), where NRI makes the container Nix's sandbox. The probe tests behaviour; it reads no sysctl. |
| The seccomp profile `nixkube/pynixd-builder.json` under the kubelet's seccomp directory (`/var/lib/kubelet/seccomp`) | Required for the sandbox container. RuntimeDefault refuses `unshare` (measured). The node DaemonSet writes the profile. |
| No AppArmor profile named | A pod that names an AppArmor profile is refused on a node without AppArmor, so nixkube names none. Ubuntu's restriction on unprivileged user namespaces is not measured; the probe decides. |
| `procMount: Unmasked` with `hostUsers: false` | Optional. Without it the sandbox binds the container's masked `/proc`. A probe decides. |
| Landlock ABI 6 | Optional. Below ABI 6 the sandbox does not scope abstract sockets. |
| cgroup v2 with a delegated memory controller | Optional for per-build cgroups (`build_cgroups_off`). pynixd's pressure monitor requires cgroup v2. |
| A CNI that enforces NetworkPolicy | Optional in effect. The policy limits a build pod to two ports of central (`ssh` and `reverse`) and the cluster DNS. With `buildPods.runner`, a runner pod can also reach ports 443 and 6443, for the API server. Without enforcement the pod's network is open. |

### Node builders

These apply only with `nixkube.nodeBuilders.enable`, and in addition to those of the build
pods.

| needs | without it |
| --- | --- |
| The label `nixkube/userns=true` on the node | The node gets no node builder. |
| NRI, and cgroup v2 | The builds have no common memory limit. Log: `memory_floor_off`. |
| Kubernetes 1.33 (`pods/resize`) | The placeholder pod keeps its first request, so the scheduler does not see the memory of the builds. |
| Linux 6.9 (`swappiness=` in `memory.reclaim`) | The kernel can swap out other programs to make room. |
| PriorityClasses -1 and -3 | Required. nixkube makes them. |

### The runner template

The runner template needs the NRI items below, and an NRI with containerd/nri
193a7fdfa4 (after v0.12.5) to remove variables. Without that fix the build
sees the eight `KUBERNETES_*` variables and `HOSTNAME`. The plugin labels each
node `nixkube/build-runner`. Set it to `"false"` by hand to keep runner pods
off a runtime without the fix. The plugin sets it to `"true"` again when it
next connects to the runtime.

## Container runtimes

What each mount path gives a pod. `ro` and `rw` are the NRI modes.

| | runc | crun | youki | gVisor (runsc) | Kata Containers |
|---|---|---|---|---|---|
| **containerd** | CSI, NRI ro/rw | CSI, NRI ro/rw | CSI, NRI ro/rw | CSI; NRI refused¹ | CSI, NRI ro², ³ |
| **CRI-O** | CSI, NRI ro/rw | CSI, NRI ro/rw | CSI, NRI ro/rw | no container runs⁴ | CSI, NRI ro², ³ |

1. gVisor keeps the container's rootfs out of the node's reach. The
   container fails with a message that says so and names CSI.
2. A VM gets `/nix` as a read-only virtio-fs share, and waits in the VM
   until the mount is done. nixkube refuses a writable `/nix`, because the tree
   is hard links into the node's store. It also refuses the `PATH=SOURCE`
   annotations, and a pod on a host-store node. nixkube detects a
   VM by its RuntimeClass handler: `nixkube.nri.vmRuntimeHandlers`, default
   `[ "kata" ]`. The wait is a static busybox that NRI puts in front of the
   container's args, because Kata checks that the command exists before any
   OCI hook runs; `crictl inspect` shows the changed args. A container that
   also mounts something under `/nix` fails with EROFS.
3. Needs Kata 4.0.0 or later. Earlier guest kernels have a use-after-free in
   virtio-fs (kata-containers#12589), without nixkube too. nixpkgs packages
   3.32.0; vivarium carries 4.2.0.
4. Measured with CRI-O 1.36.5 and runsc 20260406, on a plain busybox pod.

- NRI leaves a confidential pod alone: Contrast, and Kata's SEV-SNP, TDX
  and CoCo handlers. Such a pod brings its own store in its image, and a
  changed mount or argument fails its attestation policy. nixkube matches
  the RuntimeClass handler against `nixkube.nri.excludeRuntimeHandlers`,
  shell globs, default `[ "contrast-*" "kata-*snp*" "kata-*tdx*"
  "kata-*coco*" ]`.
- CRI-O with Kata needs `skip_mount_home = "true"` in containers-storage's
  overlay options. CRI-O refuses a Kata pod on the host network.
- When an NRI plugin returns an error, the runtime does not create the
  container. When the plugin does not answer in the 2 s request timeout, the
  runtime creates the container without the plugin's changes. Both are from the
  source of containerd 2.4.1 and CRI-O 1.38.0.
- containerd 2.3.4 to 2.4.1 starts no user-namespaced container from an image
  with zero layers ("mkdirat rootfs/proc"), with or without nixkube.
  Lillecarl/containerd#2 fixes it. CRI-O is not affected.
- nixkube finds the runtime's socket from the kubelet's `configz`
  (`containerRuntimeEndpoint`). It asks the kubelet directly, with the right to
  read `nodes/configz` and nothing else of the kubelet. The kubelet knows that
  right from Kubernetes 1.33. On an older cluster, set `nixkube.node.criSocket`.

## NRI

| needs | without it |
| --- | --- |
| NRI on in the runtime, socket `/var/run/nri/nri.sock` | The plugin waits, and **pods start without `/nix` and with no error**. Check that NRI is on before relying on it. |
| NRI API `v1alpha1` over ttrpc | Required. The bindings are generated from NRI 0.11.0; interop is measured with containerd's NRI v0.12.3. |
| The OCI `createRuntime` hook (`nri-wait`) | Required outside a VM. It gives up 30 s after the last sign of progress, which nixkube sends every 10 s. |
| containerd's NRI validator off, or without `reject_namespace_adjustment` and `reject_custom_seccomp_adjustment` | The runner template's adjustments are refused. |
| `required_plugins` in containerd's NRI validator | Optional. With `nixkube` listed, containerd refuses a pod the plugin did not see, in place of starting it without `/nix`. |

## NixKubeBundle through `image`: the loopback registry

A container names its NixKubeBundle with
`image: localhost:13337/nkb/<namespace>/<name>`, in place of the
`nixkube.nixidae.org/paths` annotation. The NRI plugin serves a 5 KB image
under every such name, on the node's loopback. Options:
`nixkube.nri.registry.{enable,port,imageAnnotations}`.

| needs | without it |
| --- | --- |
| The NRI route | Required. CSI reads only the annotation. |
| `localhost` in the node's `/etc/hosts` | Required: the image names `localhost` and nothing else. The node resolves it, so an IPv4-only or IPv6-only node works when `/etc/hosts` maps `localhost` to the loopback it has. |
| Port 13337 free on the host's `127.0.0.1` or `::1` | The plugin binds each loopback it can and logs the other. With neither, it does not start, and the error names `NIXKUBE_REGISTRY_PORT`. |
| containerd: nothing | containerd tries HTTPS on a loopback registry and does not verify it. Measured on 2.4.1. |
| CRI-O: `/etc/containers` on the host | The plugin writes its CA to `/etc/containers/certs.d/localhost:<port>/ca.crt` at each start, and CRI-O reads it on each pull. Without the directory, CRI-O refuses the registry's certificate. Measured on 1.37.2. |
| The runtime's image annotation: `io.kubernetes.cri.image-name` (containerd), `io.kubernetes.cri-o.ImageName` (CRI-O) | Fallback: the plugin reads the pod from the API server. |

- A name whose resource is not there answers 404. The pod shows
  `ErrImagePull` with "NixKubeBundle <namespace>/<name> is not there", and the
  kubelet tries again.
- The served image has an image ID of its own, not the published scratch
  image's. The kubelet records each pulled image ID with the names it
  pulled under (KEP-2535). A shared ID made the preloaded scratch image fail
  with `ErrImageNeverPull` under `imagePullPolicy: Never` (measured on
  Kubernetes 1.37.1).
- A container that names one resource in the annotation and another in
  `image` is refused. So is an image that names another namespace.

## Kubernetes and the kubelet

| needs | without it |
| --- | --- |
| Kubernetes 1.33 | On 1.30 to 1.32, set `nixkube.node.criSocket`, or the node pods restart again and again. |
| Kubernetes 1.30 | Required. The manifest has a `ValidatingAdmissionPolicy`, which lets a node pod change its own Node only. It reads the node's name from the pod's token. |
| CSI ephemeral inline volumes | Required. nixkube serves no persistent volume. |
| The CSIDriver with `fsGroupPolicy: None` | nixkube renders it. With `File`, the kubelet chowns the whole closure: about 3.4 s per pod (measured). |
| The kubelet's root at `/var/lib/kubelet` | Required. The DaemonSet mounts it as a hostPath. |
| A privileged node DaemonSet with `mountPropagation: Bidirectional` | Required. Pod Security admission must allow it in nixkube's namespace. |
| `subPath: nix` on a CSI volume that is not a farm | Required. A farm volume takes no `subPath`: the kubelet's bind drops its submounts. |
| A kubelet in its own mount namespace (Talos) | Supported: the store is a plain hostPath. Measured on Talos 1.13.9. |
| `hostUsers: false` | CSI uses a hardlink tree, or refuses on a host-store node. NRI works, composefs and rw included. `storeVolume` and the `store-volume` annotation refuse it. |
| Build pods: PriorityClasses -2 and -1, `activeDeadlineSeconds`, owner references, `DisruptionTarget` conditions | Required. Native sidecars are not needed. |
| The nixkube.nixidae.org/v1alpha1 CRD, Leases and `events.k8s.io/v1` | Required for the NixOS host rollout. |
| `net.ipv6.bindv6only=0` | Fallback: the metrics listener binds IPv4. |

A build pod opens a connection to central, and central reads the result of the
build from it. Central watches the pod's status to learn why a pod ended with no
result.

## Host OS and Nix

| needs | without it |
| --- | --- |
| A NixOS host for `nixkube.hostStore.enable` | Optional. `nixkube-host-check` labels a node with `/etc/NIXOS` `nixkube/host=nixos`, and the host-store DaemonSet takes it. Other nodes keep a store of their own. |
| On a host-store node, a Nix version that fits the host's | nixkube refuses to start its store server. An unknown host version gives a warning. [The node's store](node-store.md) has the rule for each server. |
| `systemd-run` on the host | Required for the NixOS host switch. |
| systemd-boot on the host | Required for `nixkube.host.bootAssessment`, which takes a host back to its old system after a bad boot. |

## Architectures

`nixkube.systems` defaults to `x86_64-linux` and `aarch64-linux`. nixkube
reads a node's architecture from `kubernetes.io/arch`. The seccomp profiles
cover x86_64 and aarch64.

The cluster tests run on x86_64 only. CI builds the aarch64 images, and no
test runs them.

## Tested versions

The runtime table was measured with `nix/uml` on Kubernetes 1.37, containerd
2.3.4, CRI-O 1.36.5, runc 1.4.3, crun 1.29.1, youki 0.7.0, gVisor 20260406
and Kata 4.2.0 on nested QEMU.

No test runs an older Kubernetes. The versions 1.30 and 1.33 above come from the
source of Kubernetes.

The pins today are Kubernetes 1.37.1, containerd 2.4.1, CRI-O 1.37.2, runc
1.5.2, crun 1.30.1, youki 0.7.0 and gVisor 20260406, with Linux 7.2.9 in the
QEMU node. The build pod and NRI sandbox measurements use these, and so does
the loopback registry, measured with runc in the `krun-containerd` and
`krun-crio` cells. The runtime table has not been measured again on them.
Each combination is an attribute, run by hand and not in CI:

    nix run --file . internal.umlMatrix.krun-crio.driver -- --out ./o

The `krun` cells are the ones to run. The `uml` cells are for a host with no
`/dev/kvm`: UML gives each guest one processor, and the control plane then
has no CPU left for pynixd (nixidae/nixidae#1879).

## Not measured

- Ubuntu's kernel with its restriction on unprivileged user namespaces.
- The idmap of farm binds in a pod with `hostUsers: false`.
- Recursive Nix in a build pod on nixkube's farm.
- `hostMountPath = "/"`.
- A kubelet root other than `/var/lib/kubelet`.
- Any node on aarch64.
