# Update NixOS nodes

A `NixOSRollout` changes the NixOS configuration of the cluster's own nodes,
a few at a time. A controller builds each node's system, switches the node,
and waits until the node is healthy.

```{literalinclude} nixos-rollout.nix
:language: nix
```

**`nixkube.nixosHost.enable` gives root on the nodes.** A person who can create
a Job in nixkube's namespace, or a `NixOSRollout`, chooses what the nodes run.

## What the source gives

`source.attribute` names a function in the repository's `default.nix`. The
controller calls it for each node, with the node's `name`, `labels` and
`system`, and builds the NixOS system that it returns:

```nix
{ name, labels, system }: (nixosSystem { ... }).config.system.build.toplevel
```

A root of easykubenix makes such functions:
[`generators`](https://nixidae.org/easykubenix/guides/roots.html).

Other sources:

- `source.path` is the repository as a store path. `ekn kubeapply` pushes it,
  so the cluster needs no access to Git.
- `source.secretRef` names a Secret for a private repository.
- `systems` in place of `source` names a system that you built, for each node.

## What happens to a node

1. The controller builds the system of every selected node. When one build
   fails, no node changes.
2. It switches at most `maxUnavailable` nodes at a time. The node writes the
   new system to its disk before it points the boot entry at it, so a crash
   cannot leave a boot entry for a system with files missing.
3. It waits until the node reports to the cluster and is `Ready`. When that
   takes longer than `confirmTimeout`, the node goes back to its old system,
   and the rollout stops. The node stays cordoned until a later switch works.

A system with another kernel, initrd or kernel modules needs a reboot. The
controller then drains the node, which respects PodDisruptionBudgets. When a pod does not
leave within `drainTimeout`, 5 minutes by default, the rollout stops before the reboot. With
[node builders](../node-builders.md) it waits until no build runs on the node, for at most
`nixkube.nodeBuilders.nodeDrainSeconds`, 10 minutes by default. Then it reboots the node. After such a reboot the node does not go back by itself. For that,
import nixkube's `nixosModules.host` in the NixOS configuration, and set
`nixkube.host.bootAssessment.enable`.

## Watch it

```console
$ kubectl get nixosrollouts
$ kubectl get nixosrollout workers --output yaml
```

`status.phase` is `Progressing`, `Complete` or `Halted`. `status.nodes` has the
phase and the message of each node. To continue after a halt, change the spec.
A failed build needs no change: the controller tries it again, after a minute at
first and later every half hour. `paused: true` stops before the next node.
