# Getting started

nixkube is an easykubenix module, `easykubenixModules.default`. It puts a
node DaemonSet on each node, which gives pods a Nix store through a CSI
volume or an NRI annotation, and a cache that the nodes substitute from.

## Write a deployment

Put this in `deployment.nix`:

```{literalinclude} getting-started/deployment.nix
:language: nix
```

`hostSystem` is the architecture that renders the manifest. `nixkube.systems`
names the architectures of the nodes. `node.compat` registers the old driver
name `nix.csi.store`, which a new deployment does not need.

`buildPods.enable` installs the seccomp profile that the builder pods need for
their sandbox. `builds = false` leaves out the pods that run one build each,
which [](build-pods.md) describes.

## Choose a version

`main` in the example is the newest commit. Its container images and its store
paths can come a day later: CI builds them once a day. The branch `tested` moves
when every test of a commit passed and its images are there. Name `tested` in
place of `main` for the `nixkube` source, for a cluster that matters.

The newest release tag is `v0.4.3`. It is from before the project had the name
nixkube, so this example does not work with it.

## Render it

```console
$ nix shell --file https://github.com/nixidae/easykubenix/archive/main.tar.gz packages.ekn
$ ekn --file deployment.nix render > nixkube.yaml
```

The [easykubenix getting-started page](https://nixidae.org/easykubenix/getting-started.html)
shows how `ekn kubeapply` applies it to a cluster.

## Give a pod a store

A pod asks for a store path in a CSI volume. The node mounts the closure of
that path at `/nix`:

```yaml
volumes:
  - name: nix
    csi:
      driver: nixkube
      volumeAttributes:
        x86_64-linux: /nix/store/...-hello-2.12.2
```

[Give a pod a store](guides/pod-store.md) shows the whole pod, and the other ways.
[Module options](options.md) lists every `nixkube` option.
