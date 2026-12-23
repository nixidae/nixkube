# Mount a store with NRI

With NRI, the container runtime asks nixkube before it starts a container.
nixkube looks for store paths in the command, the arguments and the environment
of the container, and mounts them with their dependencies at `/nix`:

```{literalinclude} nri.nix
:language: nix
```

There is no volume and no annotation. containerd 2 and CRI-O support NRI.
[Compatibility](../compatibility.md) says what a node needs.

## More paths

An annotation adds paths that the command does not name. The value is one or
more store paths:

```yaml
metadata:
  annotations:
    nixkube/pod: /nix/store/...-cacert       # every container of the pod
    nixkube/hello: /nix/store/...-busybox    # the container "hello"
```

A suffix gives several annotations for one container: `nixkube/hello-1`,
`nixkube/hello-2`.

## Files outside `/nix`

With `PATH=SOURCE` as the value, nixkube also mounts the source at that path of
the container.

This pod gets certificates that way, and it works on two architectures:

```{literalinclude} nri-systems.nix
:language: nix
```

`nixkube.nixidae.org/result` names one package for each container and system.
nixkube links the one for the node at `/nix/var/result`. The command then has
no store path in it, which would be right for one architecture only. A
container starts only on the systems that the annotation names.

## A writable `/nix`

`nixkube/pod-rw: "true"` lets each container write to its `/nix`, and
`nixkube/<container>-rw` changes that for one. The changes go away with the
container.

## Leave a container alone

`nixkube/pod-exclude: "true"` and `nixkube/<container>-exclude: "true"` turn
NRI off. Use them for a container that has a store of its own. A container that
mounts something at `/nix` is always left alone.

## A new node

The runtime does not wait for nixkube. On a node that just joined, a container
can start before nixkube does. It then has no `/nix`, fails with
`no such file or directory`, and the kubelet starts it again.

containerd can refuse such a container instead. Turn on the NRI validator in
containerd's configuration:

```toml
[plugins."io.containerd.nri.v1.nri".default_validator]
  enable = true
```

Then add this annotation to the pod:
`required-plugins.noderesource.dev/pod: '["nixkube"]'`. This is not tested in
nixkube (nixidae/nixidae#747).

[Annotations and attributes](../annotations.md) lists every annotation.
