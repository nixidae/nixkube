# Run two pynixd

The cluster's pynixd has one pod by default. While it restarts, nobody can build or
push, and the nodes use the public caches only. With two pods, one works and the other
one waits. When the first one fails, the second one takes over.

This uses two experiments of pynixd: a store in a bucket, and a store database on
PostgreSQL. [pynixd's guide](https://nixidae.org/pynixd/guides/postgres.html#two-pynixd-on-one-store)
explains the pair, and what a takeover does to clients and builds.

## What you need

- **A PostgreSQL database**, empty, that both pods can reach.
- **A bucket** for the files of the store. Both pods need access to it, as
  [Store paths on S3](https://nixidae.org/pynixd/guides/s3.html) describes.
- **Something that builds.** A pynixd with its store in a bucket builds nothing in its
  own pod. The builder pods do it, or [build pods](#with-build-pods).

The database and the bucket must survive the loss of a node themselves. When one of them
is down, pynixd is down.

## Set it up

Make a Secret with the [password file](https://www.postgresql.org/docs/current/libpq-pgpass.html)
of PostgreSQL:

```console
$ kubectl --namespace nixkube create secret generic pynixd-postgres --from-file=pgpass
```

Then add this:

```{literalinclude} high-availability.nix
:language: nix
```

- Do not write the password in `conninfo`: the settings are in a ConfigMap.
- `/etc/nix-key/nix_ed25519` is the cluster's signing key, which is there already.
- nixkube does not spread the two pods over the nodes (nixidae/nixidae#2196). The
  last part of the example does.
- In this example, the pods get their access to the bucket from the cloud, as the role
  of the pod or the node. With a key, mount a Secret with the file `credentials` at
  `/data/var/nixkube/root/.aws`, and set `bootSubstituters = [ ]`. The init container
  does not have the key, so it cannot read the bucket.

**The pair starts with an empty store.** It does not take the paths that your pynixd
has now.

(with-build-pods)=

### With build pods

A [build pod](../build-pods.md) connects to pynixd on a second port. nixkube does not
publish that port for two pods (nixidae/nixidae#2197), so add it:

```nix
{
  nixkube.pynixd.controller.settings.stores.local.postgres.lease.kubernetes.ports.reverse = 2235;
}
```

## Check it

`kubectl get lease` shows the pod that works:

```console
$ kubectl --namespace nixkube get lease pynixd
$ kubectl --namespace nixkube get endpointslice pynixd-holder
```

Both pods are Ready, also the one that waits. So a rollout can replace one after the
other, and it can report success before the takeover ends.

## How clients find the pod that works

With two pods, the Services `pynixd` and `pynixd-lb` have no selector. The working pod
writes its own address into an EndpointSlice for each one, and writes it again when
somebody changes it. The nodes and your clients use the same names as before. A
PodDisruptionBudget keeps one pod when you drain nodes.

pynixd's [design page](https://nixidae.org/pynixd/design/kubernetes-ha-routing.html)
has the details.
