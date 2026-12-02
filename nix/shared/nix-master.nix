/**
  A nixpkgs overlay: `nixVersions.git` builds the `nix-master` pin of
  nixidae's `flake.lock`, with nixpkgs' own packaging of master.

  nixpkgs moves its master pin by hand, weeks apart. The daily pin bump
  (`.github/workflows/pins.yml`) moves this one, so every patch on the git
  lane meets master within a day of a change there.

  The version is master's `.version` plus `pre-master`: the pin reaches a
  source as a bare tree, with no revision or date.

  # Inputs

  `src`
  : The Nix source tree, `sources.nix-master`
*/
src: _final: prev: {
  nixVersions = prev.nixVersions.extend (
    _: versions: {
      # `sourceRoot` reads `src.name`, and a pin is a bare path, unpacked as `source`.
      nixComponents_git =
        (versions.nixComponents_git.overrideSource {
          name = "source";
          outPath = "${src}";
        }).overrideScope
          (_: _: { version = "${prev.lib.fileContents "${src}/.version"}pre-master"; });
    }
  );
}
