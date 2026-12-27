# SPDX-License-Identifier: Apache-2.0

/**
  pynixd's `config.json` as part of the pod template, so that each revision of a workload reads its own.

  A ConfigMap with a fixed name gives a pod of the old revision the new file, and pynixd refuses a setting it
  does not know: an old pod restarted during a rollout then never starts again, and the StatefulSet stops there
  (nixidae/nixidae#2215). The template carries the file as an annotation, and a `downwardAPI` volume mounts it.

  Every account that can `get pods` reads the annotation, nixkube's node account among them. So the file holds no
  secret: `secretFree` refuses a PostgreSQL `conninfo` that holds a password.
*/
{ lib }:
let
  annotation = "nixkube/pynixd-config";
  # Kubernetes refuses an object whose annotations hold more, keys and values together.
  annotationLimit = 256 * 1024;
  # libpq's keyword form (`password=`) and its URI form (`postgresql://user:password@host`).
  holdsPassword =
    conninfo:
    builtins.match "(.*[[:space:]])?password[[:space:]]*=.*" conninfo != null
    || builtins.match "postgres(ql)?://[^/@]*:[^/@]*@.*" conninfo != null;
  # Options of `nixkube.pynixd.settings` that nixkube's builder manager reads, from its environment.
  managerSettings = [
    "builder-backoff-cap"
    "builder-max"
    "builder-max-age"
    "builder-min"
    "builder-startup-timeout"
    "idle-timeout"
  ];
  json = settings: builtins.toJSON (removeAttrs settings managerSettings);
in
{
  inherit annotation;

  /**
    The text of `config.json` for *settings*: without the ones that are nixkube's own, which pynixd refuses.
  */
  inherit json;

  /**
    The pod-template annotations that carry *settings*.
  */
  annotations = settings: { ${annotation} = json settings; };

  /**
    The source of a volume that holds the template's settings as `config.json`, read-only. The caller names it.
  */
  volume = {
    downwardAPI = {
      defaultMode = 292; # 444
      items = [
        {
          path = "config.json";
          fieldRef.fieldPath = "metadata.annotations['${annotation}']";
        }
      ];
    };
  };

  /**
    Assertions on *settings*, the file of the pod template *what*, and *annotations*, all of that template's
    annotations.
  */
  assertions = what: settings: annotations: [
    {
      assertion = lib.all (store: !holdsPassword (store.postgres.conninfo or "")) (
        lib.attrValues (settings.stores or { })
      );
      message = "${what}: a store's postgres.conninfo holds a password. pynixd's settings are an annotation of the pod, and every account that can get pods reads it. Put the password in a file: passfile= in conninfo, or PGPASSFILE.";
    }
    {
      assertion =
        lib.foldl' (sum: key: sum + lib.stringLength key + lib.stringLength annotations.${key}) 0 (
          lib.attrNames annotations
        ) <= annotationLimit;
      message = "${what}: the pod template's annotations, pynixd's settings among them, pass Kubernetes' limit of 256 KiB.";
    }
  ];
}
