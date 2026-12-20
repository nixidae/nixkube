# SPDX-License-Identifier: Apache-2.0

{
  callPackage,
  nixvenv,
  graphviz,
  # The Nix file the options page evaluates. See ../default.nix.
  optionsExpr,
  # huggorm, which evaluates it.
  packages,
}:
callPackage ./shared/sphinx-site.nix { inherit nixvenv; } {
  name = "nixkube";
  root = ../.;
  tools = [ graphviz ];
  inherit optionsExpr packages;
}
