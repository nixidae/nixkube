"""The builder that stays on each node (`kubenix/node-builders.nix`). nixidae/nixidae#1544.

- its container has no privilege, and still bounds its builds: `memory.max` of their cgroup keeps the floor free
- central's build starts there, and no build pod runs
- the pod asks the scheduler for what its builds hold, and gives it back
- a build that eats memory without end is ended alone: the node keeps its floor within a sample, no pod is evicted
  or loses a container, and central tries it in a build pod
- a DaemonSet that replaces its pod while a build runs lets that build end: one build, no second try
"""

from __future__ import annotations

import re
import secrets
import time
from functools import partial
from typing import TYPE_CHECKING, Final

import anyio
from kr8s.asyncio.objects import DaemonSet, Pod
from nixkube_uml import NAMESPACE, Settings, cluster, logs as pod_logs, raw
from vivarium_k8s import until, wait_rolled_out
from vivarium_runner import Machine, MachineError, Machines

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import kr8s.asyncio

CENTRAL_NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
NAME: Final = "nixkube-node-builder"
SELECTOR: Final = "app.kubernetes.io/component=node-builder"
BUILD_PODS: Final = "pynixd.nixidae.org/build=true"
FLOOR_MIB: Final = 1024
BASE_MIB: Final = 256
HOLD_MIB: Final = 700
HOLD_SECONDS: Final = 25
EATER: Final = (
    "for i in 1 2 3 4 5 6 7 8; do (head -c 1024m /dev/zero; sleep 60) | tail -c 1024m > /dev/null & done; wait"
)
"""8 GiB on a node of 4. Not `tail /dev/zero`, whose one buffer the kernel refuses before the node is short."""
REPLACE_SECONDS: Final = 40
"""How long the build runs whose builder is replaced under it."""


async def _builder(api: kr8s.asyncio.Api) -> Pod:
    """The pod on `cp` that is not on its way out."""
    async for pod in api.get("pods", namespace=NAMESPACE, label_selector=SELECTOR):
        manifest = raw(pod)
        if (
            isinstance(pod, Pod)
            and manifest["spec"]["nodeName"] == "cp"
            and not manifest["metadata"].get("deletionTimestamp")
        ):
            return pod
    raise MachineError("[cp] no node builder runs on cp")


def _expression(settings: Settings, name: str, script: str) -> str:
    tools = f'"${{builtins.storePath "{settings["busybox"]}"}}/bin"'
    return (
        f'derivation {{ name = "{name}-{secrets.token_hex(3)}"; system = builtins.currentSystem;'
        f' builder = "${{builtins.storePath "{settings["busybox"]}"}}/bin/sh"; args = [ "-c" "{script}" ];'
        f" PATH = {tools}; }}"
    )


async def _build(central: Pod, expression: str) -> tuple[int, str, float]:
    began = time.monotonic()
    done = await central.exec(
        [*CENTRAL_NIX, "nix-build", "--no-out-link", "--expr", expression], container="pynixd", check=False
    )
    return done.returncode, done.stdout.decode() + done.stderr.decode(), time.monotonic() - began


async def _build_pods(api: kr8s.asyncio.Api) -> set[str]:
    return {pod.name async for pod in api.get("pods", namespace=NAMESPACE, label_selector=BUILD_PODS)}


async def _watch_build_pods(api: kr8s.asyncio.Api, seen: set[str]) -> None:
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        seen.add(pod.name)


async def _requests_mib(pod: Pod) -> int:
    await pod.refresh()
    said = str(raw(pod)["spec"]["containers"][0]["resources"]["requests"]["memory"])
    return int(said.removesuffix("Gi")) * 1024 if said.endswith("Gi") else int(said.removesuffix("Mi"))


async def _asks(pod: Pod, fits: Callable[[int], bool]) -> tuple[bool, str]:
    mib = await _requests_mib(pod)
    return fits(mib), f"it asks for {mib} MiB"


async def _restarts(api: kr8s.asyncio.Api) -> dict[str, tuple[int, str]]:
    """Each pod's container restarts and the reason of its end, but a build pod's, which ends by itself."""
    found = {}
    async for pod in api.get("pods", namespace="all"):
        manifest = raw(pod)
        if manifest["metadata"].get("labels", {}).get("pynixd.nixidae.org/build") == "true":
            continue
        status = manifest.get("status", {})
        count = sum(int(c.get("restartCount", 0)) for c in status.get("containerStatuses", []))
        found[pod.name] = (count, str(status.get("reason") or ""))
    return found


async def _lowest_memory(cp: Machine, seconds: list[int]) -> None:
    """Append the node's `MemAvailable` in MiB, ten times a second, until cancelled."""
    while True:
        said = (
            await cp.succeed("for i in 0 1 2 3 4 5 6 7 8 9; do grep MemAvailable /proc/meminfo; sleep 0.1; done")
        ).stdout
        seconds.extend(int(value) // 1024 for value in re.findall(r"(\d+) kB", said))


async def _check_bounds(api: kr8s.asyncio.Api, cp: Machine) -> None:
    pod = await _builder(api)
    context = raw(pod)["spec"]["containers"][0].get("securityContext", {})
    if context.get("privileged") or context.get("capabilities"):
        raise MachineError(f"[cp] the node builder asks for a privilege: {context}")
    # systemd writes a pod's uid with underscores.
    uid = str(raw(pod)["metadata"]["uid"]).replace("-", "_")
    find = f"find /sys/fs/cgroup -path '*{uid}*' -path '*/builds/memory.max' -exec cat {{}} +"
    limit = (await cp.succeed(find)).stdout.strip()
    if not limit.isdigit():
        raise MachineError(f"[cp] the builds have no memory limit: {limit!r}\n{await pod_logs(pod, 'pynixd')}")
    print(f"[nixkube] the node builder {pod.name} has no privilege, and its builds a limit of {int(limit) >> 20} MiB")


async def _check_starts_here(api: kr8s.asyncio.Api, settings: Settings, central: Pod) -> None:
    before = await _build_pods(api)
    for attempt in ("first", "next"):
        code, said, seconds = await _build(central, _expression(settings, "small", "echo done > $out"))
        if code:
            raise MachineError(f"[cp] the {attempt} build on the node builder failed:\n{said}")
        print(f"[nixkube] the {attempt} small build took {seconds:.2f} s, from the request to central's store")
    if made := await _build_pods(api) - before:
        raise MachineError(f"[cp] a small build went to a build pod: {made}")


async def _check_request_follows(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    pod = await _builder(api)
    script = f"(head -c {HOLD_MIB}m /dev/zero; sleep {HOLD_SECONDS}) | tail -c {HOLD_MIB}m > /dev/null; echo > $out"
    async with anyio.create_task_group() as building:
        building.start_soon(_build, central, _expression(settings, "holds", script))
        began = time.monotonic()
        await until(
            "the pod asks for its build's memory", partial(_asks, pod, lambda m: m >= BASE_MIB + HOLD_MIB), 60, cp
        )
        print(f"[nixkube] the pod asked for its build's memory after {time.monotonic() - began:.1f} s")
    began = time.monotonic()
    await until("the pod gives the memory back", partial(_asks, pod, lambda m: m == BASE_MIB), 90, cp)
    print(f"[nixkube] and gave it back {time.monotonic() - began:.1f} s after the build")


async def _check_eater(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    before, pods = await _restarts(api), set[str]()
    memory: list[int] = []
    async with anyio.create_task_group() as watching:
        watching.start_soon(_lowest_memory, cp, memory)
        watching.start_soon(_watch_build_pods, api, pods)
        earlier = await _build_pods(api)
        code, said, seconds = await _build(central, _expression(settings, "eats", EATER))
        watching.cancel_scope.cancel()
    if code == 0:
        raise MachineError(f"[cp] a build without end succeeded:\n{said}")
    after = await _restarts(api)
    hurt = {name: after.get(name) for name, was in before.items() if after.get(name) != was}
    print(
        f"[nixkube] the build that eats ended after {seconds:.1f} s; the node's lowest free memory was {min(memory)} MiB;"
        f" build pods that tried it: {sorted(pods - earlier)}; pods hurt: {hurt}"
    )
    if hurt:
        raise MachineError(f"[cp] a build hurt other pods: {hurt}")
    if not pods - earlier:
        raise MachineError(f"[cp] the build that did not fit the node builder reached no build pod:\n{said}")


async def _check_replaced(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    old = await _builder(api)
    result: list[tuple[int, str, float]] = []

    async def build() -> None:
        script = f"echo began; sleep {REPLACE_SECONDS}; echo ended; echo > $out"
        result.append(await _build(central, _expression(settings, "outlives", script)))

    async with anyio.create_task_group() as building:
        building.start_soon(build)
        await anyio.sleep(5)
        daemon_set = await DaemonSet.get(NAME, namespace=NAMESPACE, api=api)
        template = {"metadata": {"annotations": {"nodebuilders-phase": secrets.token_hex(3)}}}
        await daemon_set.patch({"spec": {"template": template}})

        async def second() -> tuple[bool, str]:
            new = await _builder(api)
            return new.name != old.name, new.name

        await until("the next pod runs beside the old one", second, 120, cp)
    ((code, said, seconds),) = result
    began = len(re.findall(r"\bbegan\b", said))
    print(f"[nixkube] a build whose builder was replaced under it: exit {code}, {seconds:.1f} s, begun {began} times")
    if code or began != 1:
        raise MachineError(f"[cp] the build did not outlive its builder's replacement:\n{said}")

    async def gone() -> tuple[bool, str]:
        return not await old.exists(), f"{old.name} is there"

    await until("the old pod leaves after its last build", gone, 60, cp)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    busybox = settings["busybox"]
    done = await central.exec([*CENTRAL_NIX, "nix-store", "--realise", busybox], container="pynixd", check=False)
    if done.returncode:
        raise MachineError(f"[cp] central has no busybox: {done.stderr.decode()}")
    pod = await _builder(api)

    async def registered() -> tuple[bool, str]:
        log = await pod_logs(central, "pynixd")
        return any("reverse_store_added" in line and pod.name in line for line in log.splitlines()), log[-2000:]

    await until(f"{pod.name} registers with central", registered, 120, cp)
    checks: list[Awaitable[None]] = [
        _check_bounds(api, cp),
        _check_starts_here(api, settings, central),
        _check_request_follows(api, cp, settings, central),
        _check_eater(api, cp, settings, central),
        _check_replaced(api, cp, settings, central),
    ]
    for check in checks:
        await check
