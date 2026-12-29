/**
  A nixpkgs overlay: `nixVersions.git` is the `nix-master` pin of
  nixidae's `flake.lock`, built with master's own packaging
  (`packaging/dependencies.nix` and `packaging/components.nix`), as
  huggorm's `nix/determinate.nix` builds the Determinate fork.

  Not nixpkgs' `nixComponents_git` with the source swapped: nixpkgs
  vendors packaging for the master it pins, and master moves its
  dependencies ahead of nixpkgs (boost 1.93, which no nixpkgs had when
  master required it). The daily pin bump (`.github/workflows/pins.yml`)
  moves this pin, so every patch on the git lane meets master within a
  day of a change there.

  Native only: no splicing, so no cross build. The version is master's
  `.version` plus `pre-master`: the pin reaches a source as a bare tree,
  with no revision or date.

  # Inputs

  `src`
  : The Nix source tree, `sources.nix-master`
*/
src: final: prev:
let
  inherit (prev) lib;
  dependencies =
    (lib.makeScope final.newScope (
      import "${src}/packaging/dependencies.nix" {
        pkgs = final;
        inherit (final) stdenv;
      }
    )).overrideScope
      # Master makes boost 1.93 from nixpkgs' generic.nix and adds a patch to
      # the source. A nixpkgs that has 1.93 adds that patch itself, and a
      # second time it does not apply.
      (_: _: lib.optionalAttrs (final ? boost193) { inherit (final) boost193; });
  release = lib.fileContents "${src}/.version";
  components =
    (lib.makeScope dependencies.newScope (
      import "${src}/packaging/components.nix" {
        inherit lib src;
        pkgs = final;
        officialRelease = true;
        maintainers = [ ];
      }
    )).overrideAllMesonComponents
      # Keeps the `+N` that `appendPatches` adds after the release.
      (_: attrs: { version = "${release}pre-master${lib.removePrefix release attrs.version}"; });
in
{
  nixVersions = prev.nixVersions.extend (
    _: _: {
      # `boost` is the one these components link: master's, not nixpkgs'.
      # A consumer that rebuilds it, as huggorm's sanitizer lanes do, reads it here.
      nixComponents_git = components.overrideScope (_: _: { inherit (dependencies) boost; });
    }
  );
}
