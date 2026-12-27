# SPDX-License-Identifier: Apache-2.0

# `PATH=/nix/store` in a store-mount annotation: the container's own closure
# at a second path, through NRI's mount worker, as root. A virtiofsd that
# serves a VM its /nix/store asks for this.
#
#   - the second path holds the closure's files, and no other path of the node
#   - it refuses writes, also where the container can write to its /nix
#   - a mount that is at the path already does not stop it: a pod's volume
#   - a link that leaves the store is refused as a source
#
# With each tree the worker attaches: files on disk, and a bind farm, which
# holds one mount for each store path. nix/uml/probe.nix asks a real cluster.
{
  pkgs,
  lib ? pkgs.lib,
}:

let
  closure = pkgs.hello;
  outside = pkgs.writeText "on-the-node-only" "the node's";
  leaves = pkgs.runCommand "leaves-the-store" { } "mkdir $out && ln -s /etc $out/etc";
  venv = pkgs.pythonSet.mkVirtualEnv "nri-store-mount-env" { nixkube = [ ]; };

  # One process for each container: the worker keeps the namespace it enters.
  worker = pkgs.writeText "nri_store_mount.py" ''
    import queue
    import sys
    from pathlib import Path

    from src.nri.mount import _mount_worker

    pid, base, presentation, source, *closure = sys.argv[1:]
    answer: queue.Queue = queue.Queue()
    _mount_worker(
        int(pid),
        f"{base}/rootfs",
        Path(base) / "nix",
        [(Path(source), Path("/srv/store"))],
        presentation == "farm-rw",
        answer,
        "/proc",
        None if presentation == "files" else [Path(path) for path in closure],
    )
    error = answer.get_nowait()
    if error is not None:
        raise SystemExit(f"{type(error).__name__}: {error}")
  '';
in
{
  name = "nixkube-nri-store-mount";

  nodes.machine = {
    virtualisation.memorySize = 1024;
    environment.systemPackages = [ venv ];
    virtualisation.additionalPaths = [
      closure
      outside
      leaves
    ];
  };

  testScript = ''
    machine.wait_for_unit("multi-user.target")
    run = "NIXKUBE_PACKAGE=${pkgs.nixkube} NIXKUBE_NIX=${pkgs.nix} ${venv}/bin/python ${worker}"
    closure = machine.succeed("nix-store --query --requisites ${closure}").split()
    names = sorted(path.removeprefix("/nix/store/") for path in closure)
    machine.succeed("test -e ${outside}")


    def container(name, paths):
        """A mount namespace with a root in it, as a runtime leaves it at createRuntime, and a volume at /srv/store."""
        base = f"/var/c/{name}"
        machine.succeed(f"mkdir -p {base}/nix/store {base}/nix/var {base}/rootfs/srv/store {base}/rootfs/etc")
        for path in paths:
            machine.succeed(f"cp -a {path} {base}/nix/store/")
        machine.succeed(
            f"systemd-run --unit c-{name} --property PrivateMounts=yes /bin/sh -c"
            f" '${pkgs.util-linux}/bin/mount -t tmpfs -o ro volume {base}/rootfs/srv/store"
            f" && ${pkgs.coreutils}/bin/touch {base}/up && exec ${pkgs.coreutils}/bin/sleep infinity'"
        )
        machine.wait_until_succeeds(f"test -e {base}/up")
        pid = machine.succeed(f"systemctl show --property MainPID --value c-{name}").strip()
        return pid, base, f"/proc/{pid}/root{base}/rootfs"


    for presentation in ("files", "farm", "farm-rw"):
        pid, base, root = container(presentation, closure if presentation == "files" else [])
        machine.succeed(f"{run} {pid} {base} {presentation} /nix/store {' '.join(closure)}")
        served = sorted(machine.succeed(f"ls -A {root}/srv/store").split())
        assert served == names, f"{presentation}: the second path holds {served}, and the closure is {names}"
        machine.succeed(f"cmp ${closure}/bin/hello {root}/srv/store/${baseNameOf closure}/bin/hello")
        machine.fail(f"test -e {root}/srv/store/${baseNameOf outside}")
        machine.fail(f"touch {root}/srv/store/WRITTEN")
        machine.fail(f"touch {root}/srv/store/${baseNameOf closure}/WRITTEN")
        writable = machine.execute(f"touch {root}/nix/store/WRITTEN")[0] == 0
        assert writable == (presentation == "farm-rw"), f"{presentation}: /nix/store writable: {writable}"
        print(f"[{presentation}] the second path holds the closure's {len(served)} paths, read-only")

    pid, base, root = container("leaves", ["${leaves}"])
    machine.succeed(f"ln -s ${leaves} {base}/nix/var/result")
    status, said = machine.execute(f"{run} {pid} {base} files /nix/var/result/etc 2>&1")
    assert status != 0, "the worker bound a path outside the store"
    assert "outside /nix/store" in said, said
    print(f"[leaves] refused: {said.strip().splitlines()[-1]}")
  '';
}
