{ lib, pkgs, ... }:
{
  kubernetes.objects.default.Pod.hello-nri.spec = {
    restartPolicy = "Never";
    containers = lib.mkNamedList {
      hello = {
        image = "ghcr.io/nixidae/nixkube/scratch:1.0.2";
        command = [ (lib.getExe pkgs.hello) ];
      };
    };
  };
}
