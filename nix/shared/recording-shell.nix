/**
  The shell that records terminal sessions for the docs: `packages`, and nothing of your own machine. pymux comes from
  your PATH. pymux_recording.py plays the scenarios.
*/
{
  pkgs,
  packages,
  # Set for the programs in the recording, after the home directory is there.
  environment ? "",
}:
pkgs.mkShellNoCC {
  packages = [
    pkgs.bashInteractive
    pkgs.python3
  ]
  ++ packages;
  shellHook = ''
    # A program can behave differently for an AI agent: pynix opens no list for one.
    unset AI_AGENT CLAUDECODE CLAUDE_CODE CURSOR_AGENT GEMINI_CLI OPENCODE
    # pymux and the recorded programs each have their own Python packages.
    unset PYTHONPATH
    unset PYMUX TMUX XDG_CACHE_HOME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME
    export HOME=$(mktemp --directory --tmpdir=/tmp recording.XXXXXX)
    # The paths of a store are read-only. A program that still ends can write one more file.
    trap "chmod --recursive u+w $HOME; rm --recursive --force $HOME || rm --recursive --force $HOME" EXIT
    export NIX_PATH=nixpkgs=${toString pkgs.path}
    # No remote builder, so none has its name in the recording.
    export NIX_CONFIG=$'builders =\nsecret-key-files ='
    ${environment}
  '';
}
