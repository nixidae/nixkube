{ lib, pkgs, ... }:
let
  arm = import pkgs.path { system = "aarch64-linux"; };
in
{
  kubernetes.objects.default.Pod.hello-systems = {
    metadata.annotations = {
      "nixkube.nixidae.org/result" = builtins.toJSON {
        hello = {
          x86_64-linux = pkgs.hello;
          aarch64-linux = arm.hello;
        };
      };
      "nixkube/hello" = "/etc/ssl/certs=${pkgs.cacert}/etc/ssl/certs";
    };
    spec = {
      restartPolicy = "Never";
      containers = lib.mkNamedList {
        hello = {
          image = "ghcr.io/nixidae/nixkube/scratch:1.0.2";
          command = [ "/nix/var/result/bin/hello" ];
        };
      };
    };
  };
}
