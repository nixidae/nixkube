# The node's store

The node pod has a Nix store and a server for it. The CSI and NRI code of the
same pod is a client of that server, over a Unix socket.

## The server

`nixkube.node.storeServer` chooses the server:

| Value | What runs | Who writes `/nix` |
| --- | --- | --- |
| `nix-daemon`, the default | `nix daemon --store local` | Nix |
| `pynixd-daemonless` | [pynixd](https://nixidae.org/pynixd/), with a store that it manages | pynixd |

Both answer the Nix daemon protocol on the same socket. The client does not
know which one it talks to.

The server gets the paths that a node lacks. Its `nix.conf` names the cluster's
pynixd when that is on. nixkube creates the cluster's signing key, and starts
the server with that key as a trusted one. A path from pynixd must have a
signature that the node trusts.

The result of a `flakeRef` or `nixExpr` that no cache has is built on the node.

## A node that shares its host's store

With `nixkube.hostStore.enable`, a NixOS node uses the store of its host. The
node pod still runs its own server, over the same `/nix`. The host's daemon
cannot do the work: it does not know the cluster's pynixd or its SSH key.

So two servers write one store. Each takes the locks that Nix takes. Two limits
follow:

- **The version.** A newer Nix changes the database so that an older one
  cannot read it. The node asks the host's daemon for its version, and stops
  before it starts its own server when the two do not fit. `nix-daemon` must
  not be newer than the host's Nix. For pynixd, both Nix versions must be from
  2.34 to 2.36, and on the same side of 2.35.
- **An upgrade of the host.** pynixd holds a shared lock on the store while it
  runs. A host Nix that must change the database waits for it. Restart the node
  pod then.

## The client

The client is [huggorm](https://nixidae.org/huggorm/): Nix's own client code,
in the process of the node. Two things are different:

- A volume with `flakeRef` or `nixExpr` runs `nix build`, so that the evaluation
  is in a process of its own. So does the composefs image of a volume.
- `nix-store --load-db` writes the database of a volume's own store. huggorm
  cannot register a path that is already on the disk (nixidae/nixidae#1663).

At most 24 builds and downloads run in the client at the same time. Short calls,
such as the readiness check, have 8 more threads. A download that hangs does not
stop them.

At most 8 `nix build` processes for `flakeRef` and `nixExpr` run at the same
time, and at most 8 more for composefs images. So a slow expression does not stop
the mount of a store path. The pods of one namespace run at most half of the first
8, so they cannot stop the mounts of another. `nixkube.nodeBuilds` sets both
numbers. A build above its limit waits, and fails when it has no turn after one
minute; an image after `nixkube.nodeBuildTimeout`, 5 minutes by default.

Each operation is a span in the trace of its volume, with the name
`store <operation>`. An NRI mount has no trace.

nixidae/nixidae#1661 has the work that is left.
