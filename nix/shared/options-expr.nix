/**
  A source's options as a Nix file that a docs build evaluates with huggorm,
  for nixidae_options.py's `nix-options` directive. nixidae/nixidae#1969.

  The file imports the source with every input as the store path this
  evaluation already fetched, so it evaluates in the build sandbox with no
  network. It returns `{ root, repoPath, options }`.
*/
{ pkgs, sources }:
{
  # The source's name in `sources`, which is also its directory in nixidae.
  source,
  # A Nix expression for the options to document, in terms of `self`, the
  # source's outputs: `self.internal.someEvaluation.options`.
  options,
  system ? pkgs.stdenv.hostPlatform.system,
}:
pkgs.writeText "${source}-options.nix" ''
  let
    sources = builtins.fromJSON ${pkgs.lib.strings.escapeNixString (builtins.toJSON sources)};
    self = import sources.${source} {
      inherit sources;
      system = "${system}";
    };
    lib = import "''${sources.nixpkgs}/lib";
  in
  {
    root = sources.${source};
    repoPath = "${source}";
    options = lib.optionAttrSetToDocList (${options});
  }
''
