# SPDX-License-Identifier: Apache-2.0

# A burst of unpublishes against a node full of farm volumes leaves the CSI
# server's event loop free. Issue nixidae/nixidae#1829: on sg1, ~60 build pods
# per node, 54k-60k mounts, and the loop stood still for 56-69 s; Probe did
# not answer and the liveness probe killed nix-node on every node.
#
#   - publishes VOLUMES farm volumes of one closure, as `_publish` does, and
#     writes each a vol_data.json where kubelet keeps it
#   - unpublishes them all at once through `NodeServicer`, and removes each
#     vol_data.json after its answer, as kubelet does
#   - the loop's longest gap, from the burst until the sweep removed every
#     volume, stays under LIMIT seconds
{
  pkgs,
  lib ? pkgs.lib,
}:

let
  volumes = 40;
  # A closure of a few hundred paths: VOLUMES x paths mounts in the namespace.
  primary = pkgs.pythonSet.mkVirtualEnv "csi-burst-closure" { nixkube = [ ]; };
  venv = pkgs.pythonSet.mkVirtualEnv "csi-burst-env" { nixkube = [ ]; };

  burst = pkgs.writeText "csi_burst.py" ''
    import json
    import shutil
    import sys
    import threading
    import time
    import traceback
    from pathlib import Path

    import anyio

    from csi import csi_pb2
    from src.constants import CSI_GCROOTS, CSI_VOLUMES, KUBELET_PODS_PATH
    from src.csi.cleanup import TARGET_FILE
    from src.csi.server import NodeServicer
    from src.nix import open_node_store
    from src.volume import mount_farm, mount_volume, prepare_volume

    LIMIT = 0.25


    class Stream:
        def __init__(self, request):
            self.request = request
            self.sent = []

        async def recv_message(self):
            return self.request

        async def send_message(self, message):
            self.sent.append(message)


    def target(volume_id: str) -> Path:
        return KUBELET_PODS_PATH / volume_id / "volumes/kubernetes.io~csi/nix/mount"


    async def publish(volume_id: str, primary: Path) -> None:
        volume_root = CSI_VOLUMES / volume_id
        (CSI_GCROOTS / volume_id).mkdir(parents=True, exist_ok=True)
        prepared = await prepare_volume(volume_root, {primary}, primary, bind_farm=True)
        assert prepared.bind_farm, "prepare_volume fell back to a hardlink tree"
        mount_farm(volume_root, prepared.paths)
        (volume_root / TARGET_FILE).write_text(str(target(volume_id)))
        await mount_volume(volume_root / "nix", target(volume_id), True)
        (target(volume_id).parent / "vol_data.json").write_text(json.dumps({"volumeHandle": volume_id}))


    async def main() -> None:
        count, primary = int(sys.argv[1]), Path(sys.argv[2])
        ids = [f"csi-burst-{i}" for i in range(count)]
        # The guest's daemon stands in for nixkube's store server.
        async with open_node_store("daemon"):
            for volume_id in ids:
                await publish(volume_id, primary)
        mounts = len(Path("/proc/self/mountinfo").read_text().splitlines())
        print(f"[burst] {count} volumes published, {mounts} mounts in the namespace")

        gaps = []
        done = anyio.Event()
        last = [time.monotonic()]
        stuck = []
        loop_thread = threading.get_ident()

        async def tick() -> None:
            while not done.is_set():
                await anyio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last[0])
                last[0] = now

        def watchdog() -> None:
            """The loop thread's stack while it stands still: the evidence a failure needs."""
            while not done.is_set() and len(stuck) < 5:
                time.sleep(0.05)
                if time.monotonic() - last[0] > LIMIT:
                    frame = sys._current_frames().get(loop_thread)
                    if frame is not None:
                        stuck.append("".join(traceback.format_stack(frame)[-12:]))
                    time.sleep(1)

        async def unpublish(servicer: NodeServicer, volume_id: str) -> None:
            stream = Stream(csi_pb2.NodeUnpublishVolumeRequest(volume_id=volume_id, target_path=str(target(volume_id))))
            await servicer.NodeUnpublishVolume(stream)
            assert stream.sent, f"{volume_id}: no answer"
            # kubelet, after the answer.
            shutil.rmtree(KUBELET_PODS_PATH / volume_id)

        started = time.monotonic()
        last[0] = started
        threading.Thread(target=watchdog, daemon=True).start()
        async with anyio.create_task_group() as tasks:
            servicer = NodeServicer("x86_64-linux", "nixkube", tasks)
            tasks.start_soon(tick)
            async with anyio.create_task_group() as unpublishes:
                for volume_id in ids:
                    unpublishes.start_soon(unpublish, servicer, volume_id)
            answered = time.monotonic() - started
            # The sweep says nothing when it is done: the volumes going away is the only sign.
            with anyio.fail_after(120):
                while any((CSI_VOLUMES / volume_id).exists() for volume_id in ids):
                    await anyio.sleep(0.1)
            done.set()
            tasks.cancel_scope.cancel()

        swept = time.monotonic() - started
        worst = max(gaps)
        for stack in stuck:
            print("[burst] the loop stood still in:\n" + stack)
        print(f"[burst] answered in {answered:.2f}s, swept in {swept:.2f}s, longest loop gap {worst:.3f}s")
        if worst >= LIMIT:
            raise SystemExit(f"the loop stood still for {worst:.2f}s, over {LIMIT}s")


    anyio.run(main)
  '';
in
{
  name = "nixkube-csi-burst";

  nodes.machine = {
    virtualisation.memorySize = 2048;
    virtualisation.cores = 4;
    environment.systemPackages = [ venv ];
    virtualisation.additionalPaths = [ primary ];
  };

  testScript = ''
    machine.wait_for_unit("multi-user.target")
    run = (
        "NIX_CONFIG='experimental-features = nix-command'"
        " NIXKUBE_PACKAGE=${pkgs.nixkube} NIXKUBE_NIX=${pkgs.nix}"
        " ${venv}/bin/python"
    )
    paths = len(machine.succeed("nix-store --query --requisites ${primary}").split())
    print(f"[burst] the closure holds {paths} paths")
    # nixkube's log to a file: a guest command's stderr is the serial console,
    # and a burst's debug lines at serial speed block whichever thread writes
    # them. A node's container log is a pipe.
    status, out = machine.execute(f"{run} ${burst} ${toString volumes} ${primary} 2>/tmp/csi-burst.log")
    print(out)
    if status != 0:
        print(machine.succeed("tail -n 40 /tmp/csi-burst.log"))
        raise Exception(f"the burst failed: exit {status}")
  '';
}
