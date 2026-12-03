"""Stress nixkube's build pods on both routes in a held vivarium run (nixidae/nixidae#1729, #1832). By hand, not CI.

Central builds COUNT independent derivations at once, each in a build pod: once where the NRI plugin's label
sends them to the NRI store template, once with the label `false` (the CSI template). For each, the wall time,
the failures, the routes the pods took, and PID 1 on `cp`: its slowest `systemctl` answer and its largest mount
table. Run with NIXKUBE_BUILDPOD_STRESS=1 and `--cpus cp=12`, or only a few pods fit at once.

Measured 2026-12-03, 60 builds of 3 s, `cp` at 12 CPUs and 16 GiB:
  NRI 60/60 in 105 s, PID 1 slowest 0.9 s, mount table at most 417;
  CSI 60/60 in 198 s, PID 1 slowest 26.5 s, mount table at most 12,715 (systemd's watchdog is 30 s).
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import Node, Pod
from nixkube_uml import NAMESPACE, cluster, raw
from vivarium_runner import Machine, Machines

COUNT = 60
BUILD_SECONDS = 3
SAMPLE_SECONDS = 0.5
NRI_STORE = "nixkube/nri-store"
STORE_VOLUME_ANNOTATION = "nixkube.nixidae.org/store-volume"
BUILD_PODS = "pynixd.nixidae.org/build=true"
CENTRAL_NIX = ["env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock"]
PROBE = (
    "s=$(date +%s%N); systemctl show --property=Version >/dev/null; e=$(date +%s%N);"
    " echo $(( (e - s) / 1000000 )) $(wc -l < /proc/1/mountinfo)"
)


async def _label(api: kr8s.asyncio.Api, value: str) -> None:
    async for node in api.get("nodes"):
        if isinstance(node, Node):
            await node.patch({"metadata": {"labels": {NRI_STORE: value}}})


async def _pid1(cp: Machine, seen: dict[str, int]) -> None:
    """The slowest answer and the largest mount table. Sampled: PID 1's latency has no event to wait on."""
    while True:
        millis, mounts = (await cp.succeed(PROBE)).stdout.split()
        seen["slowest_ms"] = max(seen.get("slowest_ms", 0), int(millis))
        seen["peak_mounts"] = max(seen.get("peak_mounts", 0), int(mounts))
        seen["samples"] = seen.get("samples", 0) + 1
        await anyio.sleep(SAMPLE_SECONDS)


async def _pods(api: kr8s.asyncio.Api, pods: dict[str, dict[str, Any]]) -> None:  # Any: a pod manifest
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        pods[pod.name] = raw(pod)


def _route(pod: dict[str, Any]) -> str:  # Any: a pod manifest
    csi = any("csi" in volume for volume in pod["spec"].get("volumes", []))
    nri = STORE_VOLUME_ANNOTATION in pod["metadata"].get("annotations", {})
    return "csi" if csi else "nri" if nri else "none"


async def _run(api: kr8s.asyncio.Api, cp: Machine, busybox: str, route: str) -> dict[str, Any]:  # Any: a report
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    tag = secrets.token_hex(3)
    b = f"{busybox}/bin"
    expr = (
        f'builtins.genList (i: derivation {{ name = "stress-{tag}-${{toString i}}"; system = builtins.currentSystem;'
        f' builder = "${{builtins.storePath "{busybox}"}}/bin/sh";'
        f' args = [ "-c" "{b}/sleep {BUILD_SECONDS}; {b}/echo $RANDOM > $out" ];'
        f' requiredSystemFeatures = [ "nixkube-podfarm" ]; }}) {COUNT}'
    )
    earlier = {
        p.name async for p in api.get("pods", namespace=NAMESPACE, label_selector=BUILD_PODS) if isinstance(p, Pod)
    }
    seen: dict[str, int] = {}
    pods: dict[str, dict[str, Any]] = {}
    started = time.monotonic()
    async with anyio.create_task_group() as watching:
        watching.start_soon(_pid1, cp, seen)
        watching.start_soon(_pods, api, pods)
        done = await central.exec(
            [*CENTRAL_NIX, "nix-build", "--no-out-link", "--keep-going", "-j", str(COUNT), "--expr", expr],
            container="pynixd",
            check=False,
        )
        watching.cancel_scope.cancel()
    seconds = time.monotonic() - started
    err = done.stderr.decode()
    built = [line for line in done.stdout.decode().splitlines() if line.startswith("/nix/store/")]
    routes: dict[str, int] = {}
    for name, pod in pods.items():
        if name not in earlier:
            routes[_route(pod)] = routes.get(_route(pod), 0) + 1
    failures = [line for line in err.splitlines() if "failed" in line or "error" in line][:10]
    return {
        "route": route,
        "count": COUNT,
        "built": len(built),
        "seconds": round(seconds, 1),
        "pods_by_route": routes,
        "returncode": done.returncode,
        **seen,
        "failures": failures,
    }


async def _cordon(api: kr8s.asyncio.Api, name: str, *, cordoned: bool) -> None:
    """The worker guest has 1.2 GiB: with the stress requests, pods packed there OOM-killed nix-node (#1834)."""
    node = await Node.get(name, api=api)
    await node.patch({"spec": {"unschedulable": cordoned}})


async def test(vms: Machines) -> None:
    api = await cluster(vms)
    busybox = vms.settings["busybox"]
    reports = []
    await _cordon(api, vms.worker.name, cordoned=True)
    try:
        for route, label in (("nri", "true"), ("csi", "false")):
            await _label(api, label)
            report = await _run(api, vms.cp, busybox, route)
            print(f"[stress] {json.dumps(report)}", flush=True)
            reports.append(report)
    finally:
        await _label(api, "true")
        await _cordon(api, vms.worker.name, cordoned=False)
    await anyio.Path("/tmp/nri-stress.json").write_text(json.dumps(reports))
