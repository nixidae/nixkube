# SPDX-License-Identifier: Apache-2.0
"""A running container asks nixkube for store paths, and gets them bound into its pod store (nixidae/nixidae#1970).

The container's closure is busybox and the requester. It asks for hello, which its store does not hold, runs it,
and finds it read-only. A second request adds nothing, and its registration makes hello valid in the pod store's
database. The same pod in a namespace the node does not list never
starts: CreateContainer refuses it with the reason.
"""

from __future__ import annotations

import json
from typing import Any

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import Pod
from nixkube_uml import NAMESPACE, Settings, cluster, logs as pod_logs, raw
from vivarium_k8s import until
from vivarium_runner import Machine, MachineError, Machines

POD_TIMEOUT = 300
REFUSED_NAMESPACE = "default"


def _pod(namespace: str, settings: Settings, image: str, node: str) -> dict[str, Any]:  # Any: a pod manifest
    busybox, request, nix = settings["busybox"], settings["storeRequest"], settings["nix"]
    # A pod store refuses a container whose spec names a path outside its closure, and a container that asks
    # learns the name at run time. So the shell joins the name: nothing in the spec reads as hello's path.
    hello = "$H"
    joined = settings["workloadStorePath"].replace("/nix/store/", "/nix/st''ore/", 1)
    bin_ = f"{busybox}/bin"
    script = (
        f"H={joined};"
        f" [ -e {hello} ] && echo had-hello-before;"
        f" echo first=$({request} {hello});"
        f" {hello}/bin/hello && echo hello-ran;"
        f" {bin_}/touch {hello}/written 2>/dev/null || echo hello-read-only;"
        # Nix wants a home, and uid 1000 has no passwd entry here; the pod store is writable.
        f" export HOME=/nix/var;"
        f" echo second=$(PATH={nix}/bin {request} --load-db {hello});"
        f" {nix}/bin/nix-store --option store local --query --hash {hello} && echo hello-registered;"
        f" echo done; exec {bin_}/sleep 600"
    )
    return {
        "metadata": {
            "generateName": "storerequests-",
            "namespace": namespace,
            "annotations": {
                "nixkube.nixidae.org/store-volume": "store",
                "nixkube/pod": f"{busybox} {request} {nix}",
                "nixkube.nixidae.org/store-requests": "asker",
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "nodeSelector": {"kubernetes.io/hostname": node},
            "containers": [
                {
                    "name": "asker",
                    "image": image,
                    "command": [f"{bin_}/sh", "-c", script],
                    "securityContext": {"runAsUser": 1000, "runAsGroup": 1000},
                    # kubelet makes an emptyDir only for a volume some container mounts.
                    "volumeMounts": [{"name": "store", "mountPath": "/store-disk", "readOnly": True}],
                }
            ],
            "volumes": [{"name": "store", "emptyDir": {}}],
        },
    }


def _field(text: str, key: str) -> dict[str, Any]:  # Any: the requester's JSON answer
    line = next((line for line in text.splitlines() if line.startswith(f"{key}=")), f"{key}=")
    value = line.removeprefix(f"{key}=")
    return json.loads(value) if value else {}


async def _check_answered(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, image: str) -> None:
    hello = settings["workloadStorePath"]
    pod = Pod(_pod(NAMESPACE, settings, image, cp.name), api=api)
    await pod.create()

    async def said() -> tuple[bool, str]:
        await pod.refresh()
        status = raw(pod).get("status", {})
        if status.get("phase") not in ("Running", "Succeeded"):
            return False, json.dumps(status)
        text = await pod_logs(pod, "asker")
        return "done" in text, text

    text = await until(f"pod {pod.name} asks for {hello}", said, POD_TIMEOUT, cp)
    await pod.delete()
    first, second = _field(text, "first"), _field(text, "second")
    if "had-hello-before" in text:
        raise MachineError(f"[cp] the container's store held {hello} before it asked:\n{text}")
    if hello not in first.get("added", []) or "hello-ran" not in text:
        raise MachineError(f"[cp] the request did not bind {hello} into the container:\n{text}")
    if "hello-read-only" not in text:
        raise MachineError(f"[cp] the container wrote into {hello}, which is the node's:\n{text}")
    if second.get("added") != [] or hello not in second.get("paths", []):
        raise MachineError(f"[cp] a second request bound again what the container held:\n{text}")
    if "hello-registered" not in text:
        raise MachineError(f"[cp] the answer's registration did not make {hello} valid in the pod store:\n{text}")
    print(
        f"[nixkube] a running container asked for {hello}: {len(first['added'])} paths bound read-only,"
        " none on a second request",
        flush=True,
    )


async def _check_refused(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, image: str) -> None:
    pod = Pod(_pod(REFUSED_NAMESPACE, settings, image, cp.name), api=api)
    await pod.create()

    async def refused() -> tuple[bool, str]:
        await pod.refresh()
        statuses = raw(pod).get("status", {}).get("containerStatuses", [])
        waiting = [s.get("state", {}).get("waiting", {}) for s in statuses]
        message = " ".join(w.get("message", "") for w in waiting)
        if any("terminated" in s.get("state", {}) or "running" in s.get("state", {}) for s in statuses):
            raise MachineError(f"[cp] a pod in {REFUSED_NAMESPACE} started: {json.dumps(statuses)}")
        return "not one the node lets ask" in message, message or json.dumps(statuses)

    await until(f"pod {pod.name} refused in {REFUSED_NAMESPACE}", refused, POD_TIMEOUT, cp)
    await pod.delete()
    print(f"[nixkube] a pod in {REFUSED_NAMESPACE}, which the node does not list, never started", flush=True)


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    (template,) = (c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == "csi")
    await _check_answered(api, cp, settings, template["image"])
    await _check_refused(api, cp, settings, template["image"])
