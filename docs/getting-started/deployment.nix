{
  pkgs ? import <nixpkgs> { },
}:
let
  fetch = repo: builtins.fetchTarball "https://github.com/nixidae/${repo}/archive/main.tar.gz";
  easykubenix = (import (fetch "easykubenix") { inherit pkgs; }).lib.easykubenix;
  nixkube = import (fetch "nixkube") { inherit pkgs; };
in
easykubenix {
  modules = [
    nixkube.easykubenixModules.default
    {
      nixkube.enable = true;
      nixkube.hostSystem = "x86_64-linux";
      nixkube.node.compat = false;
      nixkube.buildPods = {
        enable = true;
        builds = false;
      };
    }
  ];
}
