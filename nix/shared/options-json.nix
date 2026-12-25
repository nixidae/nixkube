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
  /*
    Every source as a store path that depends on its content alone, so this
    derivation is the same in nixidae and in the exported repository. A
    member's flake.lock goes: the lock commit rewrites it after the nixidae
    commit it names, so the two trees differ there and nowhere else. The
    josh export refuses a member whose package differs.
  */
  stable = builtins.mapAttrs (
    _: path:
    if builtins.pathExists "${path}/flake.lock" then
      builtins.path {
        inherit path;
        name = "source";
        filter = file: _: file != "${toString path}/flake.lock";
      }
    else
      path
  ) sources;
  expr = pkgs.writeText "${source}-options.nix" ''
    let
      sources = builtins.fromJSON ${pkgs.lib.strings.escapeNixString (builtins.toJSON stable)};
      system = "${system}";
      self = import sources.${source} { inherit sources system; };
      lib = import "''${sources.nixpkgs}/lib";
    in
    {
      root = sources.${source};
      repoPath = "${source}";
      # The module system's own options of each submodule say nothing about the source.
      options = builtins.filter (option: !lib.elem "_module" option.loc) (lib.optionAttrSetToDocList (${options}));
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
