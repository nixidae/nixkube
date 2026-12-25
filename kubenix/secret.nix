# SPDX-License-Identifier: Apache-2.0

{
  config,
  lib,
  curPkgs,
  ...
}:
let
  cfg = config.nixkube;
in
{
  config = lib.mkIf cfg.enable {
    kubernetes.resources.${cfg.namespace} = {
      ConfigMap.ssh-config = {
        metadata.labels = cfg.labels;
        data = {
          # Keys that can connect to us
          "authorized_keys" = lib.concatLines cfg.pynixd.authorizedKeys;
          # Keys that connect to us as trusted clients
          "admin_keys" = lib.concatLines cfg.pynixd.adminKeys;
          # Keys that we can connect to
          "ssh_known_hosts" = lib.concatLines (lib.mapAttrsToList (n: v: "${n} ${v}") cfg.knownHosts);
          # Client configuration
          "ssh_config" = ''
            GlobalKnownHostsFile /etc/ssh/ssh_known_hosts /etc/ssh-dynauth/ssh_known_hosts
            WarnWeakCrypto no-pq-kex

            # The node's daemon substitutes from pynixd on every miss. An
            # address that drops the SYN cost 135 s per connect unbounded.
            Host pynixd
                User nix
                Port 22
                ConnectTimeout 5
                IdentityFile /etc/ssh-key/id_ed25519
                IdentitiesOnly yes
                StrictHostKeyChecking yes

            Host *
                User nix
                IdentityFile /etc/ssh-key/id_ed25519
                IdentitiesOnly yes
                StrictHostKeyChecking yes
          '';
        };
      };
      # Makes the SSH key and the signing key, and refuses the ones it did not make (`init_keys.py`).
      Job.init =
        let
          labels = cfg.labels // {
            "app.kubernetes.io/component" = "init";
          };
        in
        lib.mkIf cfg.deploySecrets {
          metadata.labels = labels;
          metadata.annotations = {
            "kluctl.io/hook" = "pre-deploy";
            # `before-hook-creation` runs a Job again that refused, once its objects have the label.
            "kluctl.io/hook-delete-policy" = "before-hook-creation,hook-succeeded";
            "kluctl.io/hook-wait" = "false"; # true fails CI since other resources aren't deployed yet
            # A Job's template is immutable, and it holds `images.nix`: a new
            # image fails `ekn kubeapply --converge` with "spec.template:
            # Invalid value". The program only creates what is missing, so a
            # re-run is safe.
            "kappy.dev/recreate" = "true";
          };
          spec = {
            # ttlSecondsAfterFinished = 0; # remove job when it's done
            # A refusal ends the Job at once; its pod stays, with the reason in its log.
            podFailurePolicy.rules = [
              {
                action = "FailJob";
                onExitCodes = {
                  containerName = "init";
                  operator = "In";
                  values = [ 3 ];
                };
              }
            ];
            template = {
              metadata.labels = labels;
              # The image has its own store. Without this, a node that runs
              # nixkube already fetches the image's paths first, and fails the
              # Job when no cache has them.
              metadata.annotations."nixkube/pod-exclude" = "true";
              spec = {
                restartPolicy = "Never";
                serviceAccountName = "nixkube";
                containers = lib.mkNamedList {
                  init = {
                    image = cfg.images.nix;
                    imagePullPolicy = cfg.pullPolicies.nix;
                    command = [ "nixkube-init-keys" ];
                    env = lib.mkNamedList {
                      KUBE_NAMESPACE.valueFrom.fieldRef.fieldPath = "metadata.namespace";
                    };
                    terminationMessagePolicy = "FallbackToLogsOnError";
                  };
                };
              };
            };
          };
        };
    };
  };
}
