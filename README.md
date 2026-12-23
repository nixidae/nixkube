# nixkube

[![Documentation](https://img.shields.io/badge/docs-nixidae.org-blue)](https://nixidae.org/nixkube/)

A Nix store in Kubernetes pods. A pod names a store path, and nixkube mounts it
with its dependencies at `/nix`. You build no container image and push none.

With NRI, the store path in the command is enough:

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: hello
spec:
  containers:
    - name: hello
      image: ghcr.io/nixidae/nixkube/scratch:1.0.2
      command: [/nix/store/...-hello-2.12.3/bin/hello]
```

A CSI volume does the same on every container runtime, and can also build a
flake or a Nix expression.

- [Getting started](https://nixidae.org/nixkube/getting-started.html): install
  it in a cluster.
- [Give a pod a store](https://nixidae.org/nixkube/guides/pod-store.html): CSI,
  NRI or a bundle.
- [Compatibility](https://nixidae.org/nixkube/compatibility.html): the kernels,
  container runtimes and Kubernetes versions.

[Documentation](https://nixidae.org/nixkube/)

---

*This project is made possible by*

[![Dynamist](.assets/dynamist-logo.png)](https://dynamist.se/)

