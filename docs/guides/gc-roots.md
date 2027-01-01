# Keep store paths with an object

The cluster's pynixd deletes old store paths when its disk fills up. A
`PynixdGCRoot` names paths that it must keep. Use one when a program builds
something now, and a pod mounts it later.

```{literalinclude} gc-roots.nix
:language: nix
```

**Who can write such an object in one of these namespaces can fill pynixd's disk.**
pynixd frees nothing that an object names. Limit the number of objects with a
`ResourceQuota` on `count/pynixdgcroots.nixkube.nixidae.org`. Do that in each namespace
where somebody can write them: pynixd reads the objects of the whole cluster, and
deletes nothing at its start until it has read all of them.

With an empty list pynixd holds nothing and reads no object. The objects then keep the
status that they had, also `Rooted`.

## Write one

```yaml
apiVersion: nixkube.nixidae.org/v1alpha1
kind: PynixdGCRoot
metadata:
  name: my-system
  namespace: runners
spec:
  storePaths:
    - /nix/store/0c7lkjjhzbfx9ndpqb0gagqnd5i78q1h-my-system
```

pynixd keeps each path, and everything that the path needs, until you remove it
from the list or delete the object. Always write the whole list. One program
writes one object.

A program that writes objects needs a role of its own. nixkube brings none: the
ClusterRole `nixkube-gc-roots` is for pynixd, and only reads the objects and writes
their status. Bind this one to the program's ServiceAccount:

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: gc-root-writer
  namespace: runners
rules:
  - apiGroups: [nixkube.nixidae.org]
    resources: [pynixdgcroots]
    verbs: [get, list, watch, create, patch, delete]
```

To delete the root together with another object, set an `ownerReference`. The
owner must be in the same namespace, or have none.

## In which order

pynixd can collect between a build and the object that names its result. So write
the object first:

1. Evaluate, which gives the path. Name the path, and the `.drv` if somebody else builds it.
2. Build.
3. Wait for `Rooted` with the `observedGeneration` of what you wrote.
4. Use the path. Then take the `.drv` and the older paths out of the list.

An object names at least one path. When the last one goes, delete the object.

What an evaluation reads from pynixd has no root either, such as the source of
nixpkgs. Name its path too while programs evaluate with it. Else a collection takes
it, and the next evaluation fails.

The path of a content-addressed derivation is known only after the build. Keep the
connection to pynixd open until `Rooted` is `True`.

## Read the status

```console
$ kubectl get pynixdgcroots --namespace runners
NAME        ROOTED   REASON         AGE
my-system   False    PathsMissing   4s
```

| Reason | What it means |
| --- | --- |
| `Rooted` | each path is in the store, and pynixd keeps it |
| `PathsMissing` | `status.missing` names the paths that are not in the store. pynixd keeps the others, and each missing one from the moment it comes. It does not fetch them |
| `InvalidPath` | an entry is not a store path. pynixd keeps the others |
| `NotLinked` | pynixd's disk is full. It keeps the paths, but only until it restarts |
| `NamespaceNotAllowed` | the namespace is not in `gcRoots.namespaces`. pynixd keeps nothing |

## When pynixd starts

pynixd deletes nothing until it has read all the objects. When the API server does
not answer, `nix store gc` says what pynixd waits for, and the metric
`pynixd_gc_roots_waiting` is 1. The disk can fill up meanwhile.

`min-free` in `nixkube.pynixd.controller.nixConfig` does not work together
with this: the manifest does not build. Set `gc_high_watermark` in
`nixkube.pynixd.controller.settings`.
