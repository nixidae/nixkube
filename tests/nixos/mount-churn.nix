# SPDX-License-Identifier: Apache-2.0

# Farm volume churn and systemd (PID 1). Issue nixidae/nixidae#1832: on
# sg1-n2, PID 1 logged 40k farm bind mount units in 4.5 min under a build-pod
# fan-out, then stopped; the hardware watchdog reset the node. Memory and IO
# were idle. Does mount churn starve PID 1, and does a private mount namespace
# spare it?
#
#   - HELD farms of PATHS binds each stay mounted, as on a busy node
#   - WORKERS threads mount and unmount farms of PATHS binds for SECONDS
#   - once in the root mount namespace, where PID 1 sees each bind as a unit,
#     and once in a private one, as nixkube's NRI mount worker makes them
#   - PID 1's CPU time and its slowest `systemctl` answer, for each
{
  pkgs,
  lib ? pkgs.lib,
}:

let
  churn = pkgs.writeText "mount_churn.py" ''
    import ctypes
    import json
    import os
    import subprocess
    import sys
    import threading
    import time

    PATHS = 275
    HELD = 20
    WORKERS = 8
    SECONDS = 40
    MS_BIND = 4096
    MS_REC = 16384
    MS_PRIVATE = 1 << 18
    MNT_DETACH = 2
    CLONE_NEWNS = 0x20000
    ROOT = "/run/churn"
    libc = ctypes.CDLL(None, use_errno=True)


    def mount(source, target, flags):
        if libc.mount(source.encode(), target.encode(), None, flags, None) != 0:
            raise OSError(ctypes.get_errno(), f"mount {source} {target}")


    def unmount(target):
        if libc.umount2(target.encode(), MNT_DETACH) != 0:
            raise OSError(ctypes.get_errno(), f"umount {target}")


    def farm(name):
        target = f"{ROOT}/{name}"
        for i in range(PATHS):
            os.makedirs(f"{target}/p{i}", exist_ok=True)
            mount(f"{ROOT}/store/p{i}", f"{target}/p{i}", MS_BIND)
        return target


    def unfarm(target):
        for i in range(PATHS):
            unmount(f"{target}/p{i}")


    def pid1_ticks():
        fields = open("/proc/1/stat").read().rpartition(")")[2].split()
        return int(fields[11]) + int(fields[12])


    def mounts():
        with open("/proc/1/mountinfo") as f:
            return sum(1 for _ in f)


    def run(mode):
        if mode == "private":
            if libc.unshare(CLONE_NEWNS) != 0:
                raise OSError(ctypes.get_errno(), "unshare")
            mount("none", "/", MS_REC | MS_PRIVATE)
        for i in range(PATHS):
            os.makedirs(f"{ROOT}/store/p{i}", exist_ok=True)
        held = [farm(f"held{n}") for n in range(HELD)]
        ops = [0] * WORKERS
        stop = threading.Event()

        def worker(w):
            n = 0
            while not stop.is_set():
                target = farm(f"w{w}-{n}")
                unfarm(target)
                ops[w] += 2 * PATHS
                n += 1

        threads = [threading.Thread(target=worker, args=(w,)) for w in range(WORKERS)]
        hz = os.sysconf("SC_CLK_TCK")
        before = pid1_ticks()
        peak = 0
        slowest = 0.0
        started = time.monotonic()
        for t in threads:
            t.start()
        while time.monotonic() - started < SECONDS:
            peak = max(peak, mounts())
            t0 = time.monotonic()
            subprocess.run(["systemctl", "show", "--property=Version"], check=True, capture_output=True, timeout=120)
            slowest = max(slowest, time.monotonic() - t0)
            time.sleep(0.5)
        stop.set()
        for t in threads:
            t.join()
        cpu = (pid1_ticks() - before) / hz
        for target in held:
            unfarm(target)
        elapsed = time.monotonic() - started
        return {
            "mode": mode,
            "seconds": round(elapsed, 1),
            "mount_ops": sum(ops),
            "pid1_cpu_seconds": round(cpu, 2),
            "pid1_cpu_share": round(cpu / elapsed, 3),
            "slowest_systemctl_seconds": round(slowest, 3),
            "peak_mounts_seen_by_pid1": peak,
        }


    print(json.dumps(run(sys.argv[1])))
  '';
in
{
  name = "nixkube-mount-churn";

  nodes.machine = {
    virtualisation.memorySize = 2048;
    virtualisation.cores = 4;
  };

  testScript = ''
    import json

    machine.wait_for_unit("multi-user.target")
    results = {}
    for mode in ("private", "host"):
        out = machine.succeed(f"${pkgs.python3}/bin/python3 ${churn} {mode}")
        results[mode] = json.loads(out)
        print(f"[churn] {out.strip()}")
        machine.succeed("systemctl daemon-reload")
    host, private = results["host"], results["private"]
    # Measurement for #1832; the assertion holds the mechanism, not a number.
    if private["peak_mounts_seen_by_pid1"] >= host["peak_mounts_seen_by_pid1"]:
        raise Exception("the private namespace's binds reached PID 1's mount table")
    if host["pid1_cpu_share"] <= 4 * max(private["pid1_cpu_share"], 0.01):
        raise Exception(f"host churn did not load PID 1 more than private churn: {results}")
  '';
}
