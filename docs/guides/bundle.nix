{
  lib,
  nixkubeLib,
  pkgs,
  ...
}:
let
  arm = import pkgs.path { system = "aarch64-linux"; };
  hello = nixkubeLib.bundle {
    name = "hello";
    namespace = "default";
    systems = {
      x86_64-linux.HELLO = lib.getExe pkgs.hello;
      aarch64-linux.HELLO = lib.getExe arm.hello;
    };
    config = {
      entrypoint = [ (hello.placeholder "HELLO") ];
      cmd = [ "--greeting=hi" ];
    };
  };
in
{
  kubernetes.objects.default = {
    NixKubeBundle.${hello.name} = hello.resource;
    Pod.hello-bundle = {
      metadata = { inherit (hello) annotations; };
      spec = {
        restartPolicy = "Never";
        containers = lib.mkNamedList {
          hello = {
            image = "ghcr.io/nixidae/nixkube/scratch:1.0.2";
          }
          // hello.container;
        };
      };
    };
  };
}
