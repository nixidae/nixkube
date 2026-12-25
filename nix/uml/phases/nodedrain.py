"""A node that must restart, with builds on it. nixidae/nixidae#2199, nixidae/nixidae#2200.

- `kubectl drain` evicts a running build pod with no `--force`, and the build starts again and counts no failure
- a `NixOSRollout` whose new initrd needs a reboot waits for the build on the node builder of `worker`: the build ends
  with one try, and only then the node restarts
"""

from __future__ import annotations

import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Final

import anyio
from kr8s.asyncio.objects import DaemonSet, Node, Pod
from nixkube_uml import NAMESPACE, NixOSRollout, Settings, apply, cluster, delete, raw
from vivarium_k8s import until, wait_rolled_out
from vivarium_runner import Machine, MachineError, Machines

if TYPE_CHECKING:
    import kr8s.asyncio

CENTRAL_NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
BUILDERS: Final = "nixkube-node-builder"
BUILDER_PODS: Final = "app.kubernetes.io/component=node-builder"
BUILD_PODS: Final = "pynixd.nixidae.org/build=true"
ROLLOUT: Final = "drains-builds"
POD_SECONDS: Final = 31
HELD_SECONDS: Final = 7777
"""Longer than any wait here: the test ends this build itself, by its `sleep`."""
BOOT_ID: Final = "cat /proc/sys/kernel/random/boot_id"
REBOOT_TIMEOUT: Final = 15 * 60


def _expression(settings: Settings, name: str, seconds: int) -> str:
    busybox = f'${{builtins.storePath "{settings["busybox"]}"}}'
    return (
        f'derivation {{ name = "{name}-{secrets.token_hex(3)}"; system = builtins.currentSystem;'
        f' builder = "{busybox}/bin/sh"; args = [ "-c" "echo began; sleep {seconds}; echo > $out" ];'
        f' PATH = "{busybox}/bin"; }}'
    )


class _Build:
    """A build at central, which runs while the test goes on."""

    def __init__(self, central: Pod, expression: str) -> None:
        self._central = central
        self._expression = expression
        self.ended = anyio.Event()
        self.code = -1
        self.said = ""

    async def run(self) -> None:
        command = [*CENTRAL_NIX, "nix-build", "--no-out-link", "--expr", self._expression]
        done = await self._central.exec(command, container="pynixd", check=False)
        self.code, self.said = done.returncode, done.stdout.decode() + done.stderr.decode()
        self.ended.set()

    @property
    def tries(self) -> int:
        return len(re.findall(r"\bbegan\b", self.said))


async def _pods(api: kr8s.asyncio.Api, selector: str) -> list[Pod]:
    return [pod async for pod in api.get("pods", namespace=NAMESPACE, label_selector=selector) if isinstance(pod, Pod)]


async def _sleeps(vm: Machine, seconds: int) -> bool:
    return (await vm.execute(f"ps -eo args | grep -qx 'sleep {seconds}'")).returncode == 0


async def _check_build_pod(api: kr8s.asyncio.Api, vms: Machines, settings: Settings, central: Pod) -> None:
    cp = vms.cp
    builders = await DaemonSet.get(BUILDERS, namespace=NAMESPACE, api=api)
    before = raw(builders)["spec"]["template"]["spec"].get("nodeSelector")
    await builders.patch({"spec": {"template": {"spec": {"nodeSelector": {"nodedrain-phase": "nowhere"}}}}})

    async def no_builder() -> tuple[bool, str]:
        left = [pod.name for pod in await _pods(api, BUILDER_PODS)]
        return not left, str(left)

    await until("the node builders leave", no_builder, 90, cp)
    build = _Build(central, _expression(settings, "inpod", POD_SECONDS))
    async with anyio.create_task_group() as building:
        building.start_soon(build.run)

        async def runs() -> tuple[bool, str]:
            found = [name for name in ("cp", "worker") if await _sleeps(vms[name], POD_SECONDS)]
            return bool(found), "no node runs it"

        await until("the build runs in a build pod", runs, 120, cp)
        (pod,) = await _pods(api, BUILD_PODS)
        node = raw(pod)["spec"]["nodeName"]
        flags = f"--ignore-daemonsets --delete-emptydir-data --pod-selector={BUILD_PODS} --timeout=60s"
        drained = await cp.execute(f"kubectl drain {node} {flags}")
        await (await Node.get(node, api=api)).uncordon()
        if drained.returncode:
            raise MachineError(f"[cp] a drain refused a running build pod:\n{drained.stdout}{drained.stderr}")
    print(
        f"[nixkube] kubectl drain evicted a build pod; its build ended with exit {build.code}, begun {build.tries} times"
    )
    if build.code or build.tries != 2 or "retrying" in build.said:
        raise MachineError(f"[cp] the evicted build did not start again without a failure:\n{build.said}")
    # `null` takes the key of this check away and leaves the others.
    await builders.patch(
        {"spec": {"template": {"spec": {"nodeSelector": {"nodedrain-phase": None, **(before or {})}}}}}
    )
    await wait_rolled_out(await DaemonSet.get(BUILDERS, namespace=NAMESPACE, api=api), cp)


async def _check_rollout(api: kr8s.asyncio.Api, vms: Machines, settings: Settings, central: Pod) -> None:
    cp, worker = vms.cp, vms.worker
    target = settings["hostReboot"]["worker"]
    boot = (await worker.succeed(BOOT_ID)).stdout.strip()
    build = _Build(central, _expression(settings, "held", HELD_SECONDS))

    async def entry() -> dict[str, str]:
        status: dict[str, Any] = raw(await NixOSRollout.get(ROLLOUT, api=api)).get("status") or {}
        found: dict[str, str] = (status.get("nodes") or {}).get("worker") or {}
        return found

    # The build goes to `worker` alone while `cp` is cordoned.
    await (await Node.get("cp", api=api)).cordon()
    async with anyio.create_task_group() as building:
        building.start_soon(build.run)

        async def runs() -> tuple[bool, str]:
            return await _sleeps(worker, HELD_SECONDS), "worker does not run it"

        await until("the build runs on worker's node builder", runs, 180, cp)
        rollout = {
            "apiVersion": "nixkube.nixidae.org/v1alpha1",
            "kind": "NixOSRollout",
            "metadata": {"name": ROLLOUT},
            "spec": {
                "nodeSelector": {"matchLabels": {"kubernetes.io/hostname": "worker"}},
                "systems": {"worker": target},
                "confirmTimeout": 8,
            },
        }
        await apply(api, rollout)

        async def waits() -> tuple[bool, str]:
            now = await entry()
            return "waiting for 1 builds" in now.get("message", ""), str(now)

        await until("the rollout waits for the build", waits, 300, cp)
        print(f"[nixkube] the rollout: {(await entry())['message']}")
        if build.ended.is_set() or (await worker.succeed(BOOT_ID)).stdout.strip() != boot:
            raise MachineError(f"[worker] it did not wait:\n{build.said}")
        began = time.monotonic()
        await worker.succeed(
            f"ps -eo pid,args | awk '$2 == \"sleep\" && $3 == {HELD_SECONDS} {{print $1}}' | xargs kill"
        )

        with anyio.fail_after(60):
            await build.ended.wait()
    if build.code or build.tries != 1:
        raise MachineError(f"[worker] the restart ended the build:\n{build.said}")
    await (await Node.get("cp", api=api)).uncordon()

    async def done() -> tuple[bool, str]:
        now = await entry()
        return now.get("phase") == "Done", str(now)

    await until("the rollout restarts worker into its new system", done, REBOOT_TIMEOUT, cp)
    if (await worker.succeed(BOOT_ID)).stdout.strip() == boot:
        raise MachineError("[worker] the rollout to a new initrd did not reboot it")
    print(f"[nixkube] the build ended with one try, and worker was back {time.monotonic() - began:.0f} s after it")
    await delete(await NixOSRollout.get(ROLLOUT, api=api), cp)


async def test(vms: Machines) -> None:
    api = await cluster(vms)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    await _check_build_pod(api, vms, vms.settings, central)
    await _check_rollout(api, vms, vms.settings, central)
