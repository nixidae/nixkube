/**
  A source's options as JSON, evaluated with huggorm, for nixidae_options.py's
  `nix-options` directive. nixidae/nixidae#1969.

  A Nix file imports the source with every input as the store path this
  evaluation already fetched, so huggorm evaluates it in the build sandbox
  with no network. The JSON is `{ root, repoPath, options }`.

  The evaluation is a derivation of its own, so a docs environment needs no
  huggorm: a project whose Python set pins another anyio still gets the page.
*/
{ pkgs, sources }:
{
  # The source's name in `sources`, which is also its directory in nixidae.
  source,
  # A Nix expression for the options to document, in terms of `self`, the
  # source's outputs, `lib`, `sources` and `system`:
  # `self.internal.someEvaluation.options`.
  options,
  system ? pkgs.stdenv.hostPlatform.system,
}:
let
  expr = pkgs.writeText "${source}-options.nix" ''
    let
      sources = builtins.fromJSON ${pkgs.lib.strings.escapeNixString (builtins.toJSON sources)};
      system = "${system}";
      self = import sources.${source} { inherit sources system; };
      lib = import "''${sources.nixpkgs}/lib";
    in
    {
      root = sources.${source};
      repoPath = "${source}";
      options = lib.optionAttrSetToDocList (${options});
    }
  '';
  huggorm = (import sources.huggorm { inherit pkgs sources; }).packages;
  python = (import sources.nixvenv { inherit pkgs sources; }).lib.nixvenv {
    python = pkgs.python3;
    packages = _: [
      huggorm.huggorm-bindings
      huggorm.huggorm-generated
      huggorm.huggorm
    ];
  };
in
pkgs.runCommand "${source}-options.json" { nativeBuildInputs = [ python ]; } ''
  python ${./options_eval.py} ${expr} > "$out"
''
