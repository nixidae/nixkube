# SPDX-License-Identifier: Apache-2.0

/**
  pynixd's own answer, at build, on each settings file that a manifest carries. pynixd refuses a setting it does
  not know, and the pod then restarts for ever (nixidae/nixidae#2280).

  The settings text of an object gets a derivation in its string context, which runs `pynixd check-settings`. The
  text keeps each character, and what builds the manifest builds the check first. Not an evaluation error: that
  needs import-from-derivation.

  # Inputs

  `pkgs`
  : The package set of the machine that builds, with nixkube's overlay

  `namespace`
  : `nixkube.namespace`

  `controllerSettings`
  : `nixkube.pynixd.controller.settings`, or `null` without the cluster's pynixd. Its build pod templates name
    their settings files
*/
{
  lib,
  pkgs,
  podConfig,
  namespace,
  controllerSettings,
}:
let
  # What the downward API gives a pod beside its file. A lease or a pod provisioner does not load without it.
  downward = {
    pod_name = "pynixd-0";
    pod_uid = "00000000-0000-0000-0000-000000000000";
    pod_ip = "10.0.0.1";
    pod_namespace = namespace;
  };
  annotationPath = [
    "spec"
    "template"
    "metadata"
    "annotations"
    podConfig.annotation
  ];
  isCentral =
    object:
    controllerSettings != null
    && object.kind == "StatefulSet"
    && object.metadata.name == "pynixd"
    && object.metadata.namespace or null == namespace;

  # Each file is a derivation that a template names in `PYNIXD_CONFIG`.
  buildPodFiles = lib.unique (
    lib.concatMap (
      template:
      map (env: env.value) (
        lib.filter (env: env.name == "PYNIXD_CONFIG") (
          lib.concatMap (container: container.env or [ ]) template.pod.spec.containers
        )
      )
    ) (lib.attrValues (controllerSettings.provisioning.kubernetes.templates or { }))
  );

  # The places in *object* that hold a settings file, and the options that write it.
  carriers =
    object:
    let
      dataFiles =
        option: isSettings:
        map (file: {
          path = [
            "data"
            file
          ];
          inherit option;
        }) (lib.filter isSettings (lib.attrNames object.data));
      optionOf = {
        pynixd = "nixkube.pynixd.settings, nixkube.pynixd.controller.settings or, for a build pod, nixkube.buildPods.podSettings";
        nixkube-node-builder = "nixkube.nodeBuilders.settings or nixkube.pynixd.builder.settings";
      };
    in
    if object.kind == "ConfigMap" && object.metadata.namespace or null == namespace then
      {
        builder-config = dataFiles "nixkube.pynixd.settings or nixkube.pynixd.builder.settings" (
          file: file == "config.json"
        );
        nix-node = dataFiles "nixkube.node.pynixd.settings" (lib.hasPrefix "pynixd");
      }
      .${object.metadata.name} or [ ]
    else if lib.hasAttrByPath annotationPath object then
      [
        {
          path = annotationPath;
          option =
            optionOf.${object.metadata.name} or "the pod template's annotation ${podConfig.annotation}";
        }
      ]
    else if isCentral object then
      throw "nixkube: StatefulSet pynixd carries no pynixd settings in its annotation ${podConfig.annotation}, so nothing checks them."
    else
      [ ];

  checkOf =
    object:
    { path, option }:
    let
      name = "${object.kind}-${object.metadata.name}";
      # Without the context: the check reads the settings, and builds no store path they name.
      text = builtins.unsafeDiscardStringContext (lib.getAttrFromPath path object);
      settings = pkgs.writeText "${name}.json" (builtins.toJSON (downward // builtins.fromJSON text));
    in
    pkgs.runCommand "pynixd-settings-of-${name}"
      {
        files = [ settings ] ++ lib.optionals (isCentral object) buildPodFiles;
        nativeBuildInputs = [ pkgs.pynixd-cli ];
        preferLocalBuild = true;
        inherit option;
        workload = "${object.kind} ${object.metadata.name}";
      }
      ''
        for file in $files; do
          if ! pynixd check-settings "$file" >> $out; then
            echo "pynixd refuses the settings of $workload. They come from $option." >&2
            exit 1
          fi
        done
      '';
in
{
  /**
    The checks of the settings files in one rendered object.
  */
  checksOf = object: map (checkOf object) (carriers object);

  /**
    *object* with each of its settings texts in need of its check. A transformer of `kubernetes.transformers`.
  */
  attach =
    object:
    lib.updateManyAttrsByPath (map (carrier: {
      inherit (carrier) path;
      update = lib.addContextFrom "${checkOf object carrier}";
    }) (carriers object)) object;
}
