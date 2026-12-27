# SPDX-License-Identifier: Apache-2.0

# Node builders with the store on a volume of its own (phases/besteffort.py). nixidae/nixidae#2208.
{ lib, ... }:
let
  nodes = [
    "cp"
    "worker"
  ];
  volumes = lib.cartesianProduct {
    node = nodes;
    number = [
      1
      2
    ];
  };
in
{
  nixkube.nodeBuilders = {
    volume = {
      size = "3Gi";
      storageClassName = "builders";
    };
    # Not the collection of ./node-builders.nix, which is for a disk that others fill too. `NIXKUBE_UML_YIELD=0` is the
    # control: the limits are off, and the phase must fail.
    settings = lib.mkForce (
      {
        log_level = "INFO";
      }
      // lib.optionalAttrs (builtins.getEnv "NIXKUBE_UML_YIELD" == "0") {
        stores.local.pressure = {
          yield_cpu = false;
          yield_disk_ms = null;
          others_cgroup = null;
          swap_hold = null;
        };
      }
    );
  };
  kubernetes.resources.none = {
    StorageClass.builders = {
      provisioner = "kubernetes.io/no-provisioner";
      volumeBindingMode = "WaitForFirstConsumer";
    };
    PersistentVolume = lib.listToAttrs (
      map (
        { node, number }:
        lib.nameValuePair "builders-${node}-${toString number}" {
          spec = {
            capacity.storage = "4Gi";
            accessModes = [ "ReadWriteOnce" ];
            persistentVolumeReclaimPolicy = "Retain";
            storageClassName = "builders";
            local.path = "/mnt/builder-${toString number}";
            nodeAffinity.required.nodeSelectorTerms = [
              {
                matchExpressions = [
                  {
                    key = "kubernetes.io/hostname";
                    operator = "In";
                    values = [ node ];
                  }
                ];
              }
            ];
          };
        }
      ) volumes
    );
  };
}
