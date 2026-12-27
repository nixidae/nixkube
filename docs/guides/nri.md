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
the container, read-only. The source is a store path, a file or directory in one, or
a path under `/nix/var/result`. With any other source, the container does not start.

The source can also be `/nix/store`. That is the store of the container itself: it
has the store paths of the container, and no other path of the node. Use it for a
program that serves its own store at another path, such as virtiofsd for a VM.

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

## Ask for paths while the container runs

Some containers learn only at run time which store paths they need: a CI runner,
for example. Such a container can ask nixkube, and the paths then appear in its
`/nix/store`. No container can ask until you name its namespace, as a shell
pattern:

```nix
nixkube.nri.storeRequests.namespaces = [ "ci" "nested-*" ];
```

The pod names the one container that can ask, and an `emptyDir` volume for its
`/nix`:

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: worker
  namespace: ci
  annotations:
    nixkube.nixidae.org/store-requests: worker
    nixkube.nixidae.org/store-volume: store
    nixkube/pod: /nix/store/...-busybox
    nixkube.nixidae.org/result: '{"worker": {"x86_64-linux": "/nix/store/...-nixkube-wrapped"}}'
spec:
  containers:
    - name: worker
      image: ghcr.io/nixidae/nixkube/scratch:1.0.2
      command: ["/nix/store/...-busybox/bin/sleep", "infinity"]
      securityContext: {runAsUser: 1000, runAsGroup: 1000}
      volumeMounts:
        - {name: store, mountPath: /store-disk, readOnly: true}
  volumes:
    - name: store
      emptyDir: {}
```

The mount at `/store-disk` is necessary: the kubelet makes only a volume that a
container mounts. The package `packages.nixkube` of nixkube's repository has the
command `nixkube-store-request`. Run it in the container:

```console
$ kubectl exec --namespace ci worker -- nixkube-store-request /nix/store/...-hello
{"paths": ["/nix/store/...-glibc", "/nix/store/...-hello"], "added": ["/nix/store/...-hello"]}
```

This answer is shortened. `paths` is what you asked for with its dependencies, and
`added` is the part that the container did not have.

- **nixkube downloads and does not build.** A path must be on the node already, or
  in a cache that the node uses, with a signature that the node trusts.
- **Do not write the path in the pod.** With `store-volume`, the command, the
  arguments and the environment can name only paths that the annotations give.
  A container that names another one does not start.
- **The paths are read-only, and only that container has them.** They stay until
  it ends. Ask again after a restart of the container.
- **Nix in the container does not know the paths yet.** `--load-db` also adds them
  to the container's Nix database. Set `HOME` to a directory that the user can
  write to, such as `/nix/var`.
- **Each container has a limit.** `nixkube.nri.storeRequests.maxPaths` is 20000 paths
  by default, and `nixkube.nri.storeRequests.maxBytes` is 64 GiB.
- **A pod with `hostUsers: false`, or in a virtual machine, cannot use this.**
  Neither can a pod on a node without the label `nixkube/nri-store: "true"`.

A program can also ask without the command. It connects to the Unix socket
`/run/nixkube-store/sock` as the container's user, and writes one line:
`{"paths": ["/nix/store/..."]}`. The answer is one line of JSON, with `error` when
the request fails. [A pod does not start](troubleshooting.md) lists the errors.

## Leave a container alone

`nixkube/pod-exclude: "true"` and `nixkube/<container>-exclude: "true"` turn
NRI off. Use them for a container that has a store of its own. A container that
mounts something at `/nix` is always left alone.

So is a pod in a confidential virtual machine, such as Contrast or Kata with
SEV-SNP or TDX. Its image must have its own programs.
`nixkube.nri.excludeRuntimeHandlers` lists the RuntimeClass handlers of these
runtimes, as shell patterns. A list of your own replaces the default one.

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
