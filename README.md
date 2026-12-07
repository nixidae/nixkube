# nixkube / nix + kube / nix-csi / nix-nri

[![Documentation](https://img.shields.io/badge/docs-nixidae.github.io-blue)](https://nixidae.github.io/nixkube/)

Mount /nix into Kubernetes pods using the CSI ephemeral volumes or NRI(Node Resource Interface). Volumes
share lifetime with Pods and are embedded into the Podspec.

[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/nixidae/nixkube)

## Deploying nixkube

Stick your pubkeys in ./keys and they will be imported into the module system
then run the following command and you'll have nixkube deployed.
```bash
nix run --file . internal.kubenixApply.deploymentScript -- --yes --prune
```

If you'd rather mangle YAML yourself you can use
```bash
nix build --file . internal.kubenixApply.manifestYAMLFile
```
and stuff the result into Kustomize, a blender or your Kubernetes cluster

### Which commit to deploy

Deploy the `tested` branch, or a release. CI moves `tested` to a commit of
`main` once every test of it passed, and by then its images are on ghcr.io.
`main` itself can name an image that CI has not pushed yet.

The manifest names each image by content: the init image by a tag from its
store hash, and `scratch` by digest. A release pins the init image by
digest too. To run an image this checkout did not build, set
`nixkube.images.nix` (for example to `ghcr.io/nixidae/nixkube/nix:main`)
and `nixkube.imagePullPolicy = "Always"`. To publish your own build of the
init image, run `nix run --file . internal.nixImage.pushArch.x86_64-linux`; it skips
a tag that already holds the same image.

## Deploying workloads

nixkube supports two methods for injecting Nix stores into pods:

### CSI Ephemeral Volumes (Explicit)

Request Nix stores explicitly via CSI volumeAttributes. Specify one or more:
- `storePath` - Direct nix store path (highest priority)
- `flakeRef` - Flake reference to build
- `nixExpr` - Nix expression to evaluate and build

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: hello-csi
spec:
  containers:
  - name: hello
    image: nixos/nix:latest
    volumeMounts:
    - name: nix
      mountPath: /nix
  volumes:
  - name: nix
    csi:
      driver: nixkube
      volumeAttributes:
        x86_64-linux: /nix/store/hello-......
        aarch64-linux: /nix/store/hello-......
        flakeRef: github:nixos/nixpkgs/nixos-unstable#hello
        nixExpr: |
          let
            nixpkgs = builtins.fetchTree {
              type = "github";
              owner = "nixos";
              repo = "nixpkgs";
              ref = "nixos-unstable";
            };
            pkgs = import nixpkgs { };
          in
          pkgs.hello
```

The first successful option by priority wins.

**Tip**: For command arrays and environment variables, use `lib.getExe` to reference executables without managing full store paths:

```nix
command = [ (lib.getExe pkgs.hello) ]
env = {
  name = "HELLO_CONFIG";
  value = pkgs.hello-config;
}
```

### NRI Plugin (Automatic via Annotations)

NRI mounts a `/nix` into each container that names a store path in its
command, args or env, or in a `nixkube/pod` or `nixkube/<container>`
annotation:

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: hello-nri
  annotations:
    nixkube/pod: /nix/store/hello-......
spec:
  containers:
  - name: hello
    image: nixos/nix:latest
    # /nix is automatically mounted by NRI plugin
```

A store path is one system's build. For one pod spec that runs on every
system, name each container's package for each system in
`nixkube.nixidae.org/result`, as JSON. The node fetches its own system's
entry and links it at `/nix/var/result`, as the CSI volume does with
`volumeAttributes`. The command then names no store path:

```yaml
metadata:
  annotations:
    nixkube.nixidae.org/result: |
      {"hello": {"x86_64-linux": "/nix/store/hello-......",
                 "aarch64-linux": "/nix/store/hello-......"}}
spec:
  containers:
  - name: hello
    image: ghcr.io/nixidae/nixkube/scratch:1.0.2
    command: [/nix/var/result/bin/hello]
```

A container in the map with no build for the node's system fails to
start, with the reason in the pod's events. A pod store (the
`nixkube.nixidae.org/store-volume` annotation) is one `/nix` for the
whole pod, so its map names one container at most. A store mount may
read from the result, so its source is the same on every system:
`nixkube/hello: /etc/passwd=/nix/var/result/etc/passwd`.

### Runtime compatibility

The [compatibility page](https://nixidae.github.io/nixkube/compatibility.html)
lists what nixkube needs from a node and a cluster: the kernel, the container
runtime and OCI runtime, NRI, Kubernetes, and what nixkube does without each.

Examples:
* [multi-system example](https://github.com/Lillecarl/hetzkube/blob/4ed76ec77bfb104d1c2307b1ba178efa61dd34e2/kubenix/modules/cheapam.nix#L113)
* [single-system ci example(s)](https://github.com/Lillecarl/nix-csi/blob/3179e5f8383e760bbef313300a224e44f18722c7/kubenix/ci/default.nix)

[Documentation](https://nixidae.github.io/nixkube/)

---

*This project is made possible by*

[![Dynamist](.assets/dynamist-logo.png)](https://dynamist.se/)

