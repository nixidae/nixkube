# Give a pod a store

A container finds its programs in `/nix/store`. nixkube puts the store paths
there, with their dependencies. The image of the container then needs no
programs at all: `ghcr.io/nixidae/nixkube/scratch` is an empty one.

There are three ways to say which paths a container gets:

| | [CSI volume](csi.md) | [NRI](nri.md) | [NixKubeBundle](../bundles.md) |
| --- | --- | --- | --- |
| You write | A volume and its mount | A store path in the command, or an annotation | An object, and its name in the pod |
| Needs on the node | Nothing more than nixkube | A container runtime with NRI on | The same as NRI |
| One pod for several architectures | Yes | Yes, with the `result` annotation | Yes |
| Can build a flake or an expression | Yes | No | No |
| Files outside `/nix` | No | Yes | Yes |
| Can also become an image | No | No | Yes |
| When nixkube does not run on the node | The pod waits | The container starts without `/nix`, and fails | The same as NRI |

**Start with CSI.** It works on each container runtime, and a pod waits until
its store is there. Use NRI when you do not want to add a volume to each pod,
or when a container needs a file outside `/nix`. Use a bundle when a container
needs several paths for each architecture.

## Where the paths come from

A node downloads store paths. It asks the cluster's pynixd, then
`cache.nixos.org` and `nixkube.cachix.org`, which has nixkube's own programs. A
path that you built yourself must be in one of them before the pod starts, with a
signature that the node trusts. `ekn kubeapply` and `ekn deploy` push the paths of
your manifests when `ekn.cacheTo` names the cluster's pynixd:

```nix
ekn.cacheTo = "ssh-ng://nix@pynixd.example.com:2222";
```

pynixd does not sign these paths by default (nixidae/nixidae#2098).
[The parts in the cluster](../architecture/cluster.md) shows the settings that turn
it on. [Apply to a cluster](https://nixidae.org/easykubenix/guides/apply.html) has
the details of the push.

## Is something wrong?

[A pod does not start](troubleshooting.md) lists what to look at.
