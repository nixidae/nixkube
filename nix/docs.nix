# SPDX-License-Identifier: Apache-2.0

{
  callPackage,
  nixvenv,
  graphviz,
  # The options page's JSON. See ../default.nix.
  optionsJson,
}:
callPackage ./shared/sphinx-site.nix { inherit nixvenv; } {
  name = "nixkube";
  root = ../.;
  tools = [ graphviz ];
  inherit optionsJson;
}
