# SPDX-License-Identifier: Apache-2.0

{ pkgs }:
let
  version = "1.0.2";

  # The digest of the index below. A manifest pins it as a literal, so
  # rendering one builds no image; `index` fails when it builds anything else.
  inherit (import ./nix/scratch-digest.nix) digest;

  mkEmptyImage =
    GOARCH:
    pkgs.runCommand "scratch-${GOARCH}-${version}"
      {
        nativeBuildInputs = [ pkgs.umoci ];
      }
      ''
        umoci init --layout $out
        umoci new --image $out:${GOARCH}
        # One layer of empty mount points. containerd's overlay snapshotter maps a
        # zero-layer rootfs's owner twice, and a `hostUsers: false` pod then fails
        # at mkdirat rootfs/proc (containerd/containerd#14532, nixidae/nixidae#1191).
        umoci unpack --rootless --image $out:${GOARCH} bundle
        mkdir bundle/rootfs/{proc,sys,dev,etc,run,tmp}
        chmod 1777 bundle/rootfs/tmp
        umoci repack --no-history --image $out:${GOARCH} bundle
        umoci config --image $out:${GOARCH} \
          --config.env PATH=/nix/var/result/bin \
          --architecture ${GOARCH} \
          --os linux
      '';

  x86Image = mkEmptyImage "amd64";
  armImage = mkEmptyImage "arm64";

  /**
    The multi-arch index that `push` publishes as `scratch:${version}`, and
    its digest, built here rather than read back from the registry.

    **The bytes are the ones `crane index append` writes**, key order included,
    so this digest is the published one. umoci honours `SOURCE_DATE_EPOCH`, so
    both images are reproducible, and the index is a function of their two
    manifests. `push` fails when the registry disagrees.
  */
  index =
    pkgs.runCommand "scratch-index-${version}"
      {
        nativeBuildInputs = [ pkgs.jq ];
      }
      ''
        entry() {
          jq --join-output --arg arch "$2" \
            '.manifests[0] | "{\"mediaType\":\"\(.mediaType)\",\"size\":\(.size),\"digest\":\"\(.digest)\",\"platform\":{\"architecture\":\"\($arch)\",\"os\":\"linux\"},\"artifactType\":\"application/vnd.oci.image.config.v1+json\"}"' \
            "$1/index.json"
        }
        mkdir $out
        printf '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[%s,%s]}' \
          "$(entry ${x86Image} amd64)" "$(entry ${armImage} arm64)" > $out/index.json
        printf 'sha256:%s' "$(sha256sum < $out/index.json | cut -d' ' -f1)" > $out/digest
        if [ "$(cat $out/digest)" != ${digest} ]; then
          echo "the scratch index is $(cat $out/digest), and nix/scratch-digest.nix pins ${digest}" >&2
          exit 1
        fi
      '';

  /**
    The scratch image with a label, so its config, and so its image ID, is
    not the published scratch's. The kubelet records each pulled image ID
    with the names it was pulled under (KEP-2535). Once a registry name
    shares scratch's ID, a pod that names the preloaded scratch is no
    longer "preloaded": with `imagePullPolicy: Never` it fails with
    ErrImageNeverPull, measured on Kubernetes 1.37.1.
  */
  mkServedImage =
    GOARCH: image:
    pkgs.runCommand "scratch-served-${GOARCH}-${version}"
      {
        nativeBuildInputs = [ pkgs.umoci ];
      }
      ''
        cp -r --no-preserve=mode ${image} $out
        umoci config --no-history --image $out:${GOARCH} \
          --config.label org.nixidae.nixkube.registry=storepaths
        umoci gc --layout $out
      '';

  /**
    What nixkube's loopback registry serves under every
    `localhost:<port>/storepaths/<namespace>/<name>`: an index of the two
    served images and their blobs, in one OCI layout. `src/nri/registry.py`.
  */
  registryLayout =
    let
      x86 = mkServedImage "amd64" x86Image;
      arm = mkServedImage "arm64" armImage;
    in
    pkgs.runCommand "scratch-registry-${version}"
      {
        nativeBuildInputs = [ pkgs.jq ];
      }
      ''
        entry() {
          jq --compact-output --arg arch "$2" \
            '.manifests[0] | {mediaType, size, digest, platform: {architecture: $arch, os: "linux"}}' \
            "$1/index.json"
        }
        mkdir -p $out/blobs/sha256
        printf '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[%s,%s]}' \
          "$(entry ${x86} amd64)" "$(entry ${arm} arm64)" > $out/index.json
        # The two images share their layer, so two copies: one cp refuses a
        # second source for a file it has just made.
        cp ${x86}/blobs/sha256/* $out/blobs/sha256/
        cp --force ${arm}/blobs/sha256/* $out/blobs/sha256/
      '';

  push =
    let
      registry = "ghcr.io/nixidae/nixkube/scratch";
      x86Tag = "${registry}:${builtins.baseNameOf x86Image}";
      armTag = "${registry}:${builtins.baseNameOf armImage}";
    in
    pkgs.writeShellApplication {
      name = "push";
      runtimeInputs = [ pkgs.crane ];
      text = ''
        set -euo pipefail

        crane auth login --username "$REPO_USERNAME" --password "$REPO_TOKEN" ghcr.io

        crane push ${x86Image} ${x86Tag}
        crane push ${armImage} ${armTag}

        crane index append \
          --manifest ${x86Tag} \
          --manifest ${armTag} \
          --tag ${registry}:${version}

        crane index append \
          --manifest ${x86Tag} \
          --manifest ${armTag} \
          --tag ${registry}:latest

        expected="$(cat ${index}/digest)"
        for tag in ${version} latest; do
          published="$(crane digest ${registry}:$tag)"
          if [ "$published" != "$expected" ]; then
            echo "${registry}:$tag is $published, and the index built here is $expected" >&2
            exit 1
          fi
        done
      '';
    };

in
{
  inherit
    digest
    index
    push
    registryLayout
    x86Image
    armImage
    ;
}
