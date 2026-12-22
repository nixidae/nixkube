{ lib, pkgs, ... }:
let
  arm = import pkgs.path { system = "aarch64-linux"; };
in
{
  kubernetes.objects.default.Pod.hello-csi.spec = {
    restartPolicy = "Never";
    containers = lib.mkNamedList {
      hello = {
        image = "ghcr.io/nixidae/nixkube/scratch:1.0.2";
        command = [ "hello" ];
        volumeMounts = lib.mkNamedList {
          nix = {
            mountPath = "/nix";
            subPath = "nix";
          };
        };
      };
    };
    volumes = lib.mkNamedList {
      nix.csi = {
        driver = "nixkube";
        readOnly = true;
        volumeAttributes = {
          x86_64-linux = pkgs.hello;
          aarch64-linux = arm.hello;
        };
      };
    };
  };
}
