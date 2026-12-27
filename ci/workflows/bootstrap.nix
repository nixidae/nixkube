# What every job of every workflow here needs before it does anything of
# its own, as the `ghanix` options a job asks for by name.
#
# A file of its own so that a second workflow takes the same values. Issue
# #33 is what two copies cost: the substituters in two places, and nothing
# made them agree.
{ lib }:
rec {
  # A checkout and Nix. nixidae's nix/ci.nix gives every job pynixd as the
  # daemon, and nixidae.cachix.org to read.
  #
  # No `extra-platforms`. Each architecture is built on a runner of that
  # architecture -- `build-arm64` is `ubuntu-24.04-arm` -- so nothing here
  # needs emulation, and permitting it only means an accidental
  # cross-architecture build runs for hours under qemu instead of failing
  # at once.
  bootstrap = {
    checkout.enable = true;
    nix.install.enable = true;
    # The cache that `internal.push` writes. The jobs push to it themselves.
    nix.cachix = {
      extraPullNames = [ "nixkube" ];
      publicKeys.nixkube = "nixkube.cachix.org-1:H8UE0jlI9pxHexK/NhDmEoLDarJXp1WTymQrsajlh7M=";
    };
  };

  /*
    What a job that boots a guest needs on top.

    passt unshares a user namespace before it serves the guest's uplink and
    exits if it cannot, and QEMU opens /dev/kvm. Issue #35 is what the
    first of those cost when the step was missing: every guest booted with
    no network and reported it, minutes later, as a name that would not
    resolve.

    `mkMerge` and not `//`, which is shallow: an addition under `nix` would
    otherwise replace the whole install block and take the substituters
    with it, silently.
  */
  guest = lib.mkMerge [
    bootstrap
    {
      userNamespaces.enable = true;
      openKvm.enable = true;
      # virtiofsd serves each guest's store with one descriptor per inode
      # the guest knows, and the runner's hard `nofile` ran out in `host`
      # (nixidae/nixidae#1798).
      limits.enable = true;
    }
  ];
}
