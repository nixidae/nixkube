{
  nixkube.pynixd = {
    replicas = 2;

    controller.settings.stores.local = {
      type = "local-socket";
      store_path = "/data/central";
      managed = true;
      no_schedule = true;
      bucket = {
        type = "s3-binary-cache";
        bucket = "example-nix-store";
        region = "eu-north-1";
        secret_key = "/etc/nix-key/nix_ed25519";
      };
      postgres = {
        conninfo = "host=db.example.org dbname=pynixd user=pynixd passfile=/etc/pynixd-postgres/pgpass";
        lease = { };
      };
    };

    extraVolumes.postgres.secret = {
      secretName = "pynixd-postgres";
      defaultMode = 256; # 0400: PostgreSQL ignores a password file that others can read.
    };
    extraVolumeMounts.postgres.mountPath = "/etc/pynixd-postgres";
  };

  # One node must not take both pods with it.
  kubernetes.resources.nixkube.StatefulSet.pynixd.spec.template.spec.topologySpreadConstraints = [
    {
      maxSkew = 1;
      topologyKey = "kubernetes.io/hostname";
      whenUnsatisfiable = "DoNotSchedule";
      labelSelector.matchLabels."app.kubernetes.io/component" = "pynixd";
    }
  ];
}
