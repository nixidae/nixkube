/**
  A source's Sphinx site: `docs/` built to HTML, with warnings as errors.
  nixidae/nixidae#1347.

  `callPackage` it from `python3Packages`. The Python arguments have defaults
  because a source that passes its own `pythonEnv` may have no such scope.
*/
{
  lib,
  stdenvNoCC,
  fetchurl,
  runCommand,
  python ? null,
  sphinx ? null,
  myst-parser ? null,
  furo ? null,
  nixvenv ? null,
}:
{
  # The source's name. The derivation is `<name>-docs`.
  name,
  # The source's root directory.
  root,
  # What Sphinx reads beyond `docs/` and the shared Sphinx files in `nix/shared/`.
  files ? [ ],
  # The packages autodoc imports.
  packages ? [ ],
  # An environment with `sphinx-build`.
  pythonEnv ? nixvenv {
    inherit python;
    packages =
      _:
      packages
      ++ [
        sphinx
        myst-parser
        furo
      ];
    executables = [ "sphinx-build" ];
  },
  # Programs Sphinx runs, such as graphviz's `dot`.
  tools ? [ ],
  # Generated pages: each file goes to `docs/<page>` before the build.
  pages ? { },
  # The options a `nix-options` directive renders: an options-json.nix
  # result, or an attribute set of them that `:source:` picks from.
  optionsJson ? null,
  # The sites whose names this site links, by project: `{ huggorm = <site>; }`.
  # The links follow the dependencies of the code. Two sites that read each
  # other's inventory cannot build, so a link back is a URL.
  inventories ? { },
  # Whether a page plays a terminal recording (nixidae_recording.py).
  recordings ? false,
}:
let
  # The site serves the player, so a reader's browser asks no other host.
  player =
    runCommand "asciinema-player-3.19.0"
      {
        src = fetchurl {
          url = "https://registry.npmjs.org/asciinema-player/-/asciinema-player-3.19.0.tgz";
          hash = "sha512-iS+5f8PPlCOPiMcoXBGXep0wwTc0xfjx0kL8xvgTRjev4oomfMR4tOXL44mB0PdVZbN5mTDOjY7wEvjX5P0rUg==";
        };
      }
      ''
        tar --extract --gzip --file $src
        mkdir --parents $out/asciinema-player
        cp package/LICENSE package/dist/bundle/asciinema-player.css package/dist/bundle/asciinema-player.min.js \
          $out/asciinema-player
      '';
in
stdenvNoCC.mkDerivation {
  pname = "${name}-docs";
  version = "0";

  src = lib.fileset.toSource {
    inherit root;
    fileset = lib.fileset.unions (
      [
        (root + "/docs")
        (root + "/nix/shared/sphinx_shared.py")
        (root + "/nix/shared/nixidae_sphinx.py")
        (root + "/nix/shared/nixidae_options.py")
        (root + "/nix/shared/nixidae_api.py")
        (root + "/nix/shared/nixidae_reference.py")
        (root + "/nix/shared/nixidae_recording.py")
        (root + "/nix/shared/nixidae_sidebar.py")
        (root + "/nix/shared/nixidae_names.py")
        (root + "/nix/shared/sphinx-static")
        (root + "/nix/shared/sphinx-templates")
      ]
      ++ files
    );
  };

  nativeBuildInputs = [ pythonEnv ] ++ tools;

  env =
    lib.optionalAttrs (optionsJson != null) {
      NIXIDAE_OPTIONS_JSON = builtins.toJSON (
        lib.mapAttrs (_: toString) (
          if lib.isDerivation optionsJson then { default = optionsJson; } else optionsJson
        )
      );
    }
    // lib.optionalAttrs (inventories != { }) {
      NIXIDAE_INVENTORIES = builtins.toJSON (lib.mapAttrs (_: site: "${site}/objects.inv") inventories);
    }
    // lib.optionalAttrs recordings { NIXIDAE_ASCIINEMA_PLAYER = "${player}"; };

  buildPhase = lib.concatLines (
    [ "runHook preBuild" ]
    ++ lib.mapAttrsToList (page: file: "cp ${file} docs/${page}") pages
    ++ [
      (
        "NIXIDAE_DOCS_OFFLINE=1 "
        + "sphinx-build -b html docs \"$out\" -W"
        + lib.optionalString (pages != { }) (
          " -D nixidae_generated="
          + lib.concatMapStringsSep "," (lib.removeSuffix ".md") (lib.attrNames pages)
        )
      )
      "runHook postBuild"
    ]
  );

  dontInstall = true;
}
