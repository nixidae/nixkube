# SPDX-License-Identifier: Apache-2.0

/**
  One system's root init for a StorePaths resource's `init` (RFC-009
  Proposal 7), rendered by dinix's `rootinit.nix`, the module dinix-init's
  spec comes from too. Modules reach it as `nixkubeLib.rootInit`.

  # Inputs

  `pkgs`
  : The system's package set: the CA bundle, iana-etc and the rendered /etc
    files come from it.

  `modules`
  : Modules that set `rootInit.*`: accounts, dirs, copies, links.

  # Output

  The value for `init.<system>` in `nixkubeLib.storePaths`.
*/
{ lib, dinix }:
{
  pkgs,
  modules ? [ ],
}:
(lib.evalModules {
  modules = [
    (dinix + "/rootinit.nix")
    { _module.args.pkgs = pkgs; }
  ]
  ++ modules;
}).config.rootInit.init
