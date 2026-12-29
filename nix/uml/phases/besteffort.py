"""Builds of a node builder take what the node's other work leaves. nixidae/nixidae#2208.

The other work is a pod that asks for nothing, and a service of the node. The builder has no privilege, and its store is on
a volume of its own (../best-effort.nix).

- a build that wants every core gets little beside each of them, and all of the idle cores without them
- a build that eats memory, first on the node builder and then in a build pod, has nothing swapped out, on a node with swap (without
  the limits this one swaps out only some MiB; pynixd's own test has the clear control)
- the kernel swaps only as its last resort while a build writes files, and as the node says afterwards, also when the builder is killed
- and as the node says when the whole builder is killed, and no other one follows on that node
- a build that writes is held back while the service syncs on another partition of the same disk, and is not without it
- a build that fills the volume ends, and the builder takes the next one

`NIXKUBE_UML_YIELD=0` runs it without the limits: all but the last then fail. `pynixd/tests/derivations/best-effort` measures
each limit against the same work without it.
"""

from __future__ import annotations

import json
import secrets
import signal
from typing import TYPE_CHECKING, Final

import anyio
from kr8s.asyncio.objects import DaemonSet, Node, Pod
from nixkube_uml import NAMESPACE, Settings, cluster, logs as pod_logs, raw
from vivarium_k8s import until, wait_rolled_out
from vivarium_runner import FileKind, Machine, MachineError, Machines

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import kr8s.asyncio

CENTRAL_NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
NAME: Final = "nixkube-node-builder"
SELECTOR: Final = "app.kubernetes.io/component=node-builder"
CORES: Final = 4
MEASURE_SECONDS: Final = 10
SHARE: Final = 0.15
"""The most that builds may get of what other work gets when both want every core."""
UNIT: Final = "other-work"
HELD: Final = ("1", "0x0000")
NODES_OWN: Final = ("60", "0x0007")
"""``vm.swappiness`` and ``lru_gen/enabled``, while builds run and as Linux starts."""


def _expression(settings: Settings, name: str, script: str) -> str:
    busybox = f'${{builtins.storePath "{settings["busybox"]}"}}'
    return (
        f'derivation {{ name = "{name}-{secrets.token_hex(3)}"; system = builtins.currentSystem;'
        f' builder = "{busybox}/bin/sh"; args = [ "-c" "{script}" ]; PATH = "{busybox}/bin"; }}'
    )


class _Node:
    """`cp`, with central, the node builder, and the cgroup of its builds."""

    def __init__(self, api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod, builder: Pod) -> None:
        self.api, self.cp, self.settings, self._central, self.builder = api, cp, settings, central, builder
        self.builds = ""

    async def find_builds(self) -> None:
        uid = str(raw(self.builder)["metadata"]["uid"]).replace("-", "_")
        find = f"find /sys/fs/cgroup/kubepods.slice -path '*{uid}*' -name builds -type d"
        self.builds = (await self.cp.succeed(find)).stdout.strip()
        if not self.builds:
            raise MachineError(f"[cp] the builds have no cgroup:\n{await pod_logs(self.builder, 'pynixd')}")

    async def build(self, name: str, script: str) -> tuple[int, str]:
        done = await self._central.exec(
            [*CENTRAL_NIX, "nix-build", "--no-out-link", "--expr", _expression(self.settings, name, script)],
            container="pynixd",
            check=False,
        )
        return done.returncode, done.stdout.decode() + done.stderr.decode()

    async def central_log(self) -> str:
        return await pod_logs(self._central, "pynixd")

    async def cores(self, cgroup: str) -> tuple[float, float]:
        """The cores that the builds and *cgroup* use, over some seconds."""
        read = f"for one in {self.builds} {cgroup}; do awk '/^usage_usec/ {{ print $2 }}' $one/cpu.stat; done"
        said = (await self.cp.succeed(f"{read}; sleep {MEASURE_SECONDS}; {read}", timeout=60)).stdout.split()
        first, second = [int(word) for word in said[:2]], [int(word) for word in said[2:]]
        used = [(b - a) / 1e6 / MEASURE_SECONDS for a, b in zip(first, second, strict=True)]
        return used[0], used[1]

    async def wants_cores(self, cgroup: str) -> None:
        """Wait until *cgroup* has run for a core-second, and then for the builds to give way."""

        async def ran() -> tuple[bool, str]:
            said = await self.cp.files.read_text(f"{cgroup}/cpu.stat")
            return int(said.split()[1]) > 1_000_000, said

        await until(f"{cgroup} uses the processor", ran, 60, self.cp)
        await anyio.sleep(3)

    async def swaps(self, wanted: tuple[str, str], seconds: float) -> None:
        """Wait until the kernel's two settings are *wanted*."""

        async def there() -> tuple[bool, str]:
            files = ("/proc/sys/vm/swappiness", "/sys/kernel/mm/lru_gen/enabled")
            values = tuple([(await self.cp.files.read_text(path)).strip() for path in files])
            return values == wanted, f"they are {values}"

        await until(f"vm.swappiness and lru_gen are {wanted}", there, seconds, self.cp)

    async def swapped_out(self) -> int:
        return (await self.cp.memory.counters())["pswpout"] // 256


async def _pod(node: _Node, script: str) -> Pod:
    """A pod with no request on `cp`, that runs *script* with busybox."""
    tools = f"{node.settings['busybox']}/bin"
    job = json.loads(await anyio.Path(node.settings["probeRo"]).read_text())
    spec = job["spec"]["template"]["spec"]
    spec["restartPolicy"] = "Never"
    spec["nodeSelector"] = {"kubernetes.io/hostname": node.cp.name}
    spec["terminationGracePeriodSeconds"] = 0
    (container,) = (one for one in spec["containers"] if one["name"] == "csi")
    spec["containers"] = [container]
    container.pop("resources", None)
    container["command"] = [f"{tools}/sh", "-c", f"PATH={tools}; {script}"]
    pod = Pod({"metadata": {"generateName": "other-", "namespace": NAMESPACE}, "spec": spec}, api=node.api)
    await pod.create()

    async def running() -> tuple[bool, str]:
        await pod.refresh()
        return raw(pod).get("status", {}).get("phase") == "Running", json.dumps(raw(pod).get("status", {}))

    await until(f"pod {pod.name} runs", running, 120, node.cp)
    return pod


def _spin(processes: int, seconds: int) -> str:
    return f"for i in $(seq {processes}); do timeout {seconds} sh -c 'while :; do :; done' & done; wait"


async def _check_cpu(node: _Node) -> None:
    async with anyio.create_task_group() as building:
        building.start_soon(node.build, "spins", f"{_spin(2 * CORES, 90)}; echo > $out")

        async def busy() -> tuple[bool, str]:
            used, _ = await node.cores(node.builds)
            return used > 1.5, f"the builds use {used:.2f} cores"

        await until("a build uses the idle cores", busy, 60, node.cp)
        alone, _ = await node.cores(node.builds)
        pod = await _pod(node, _spin(CORES, 600))
        uid = str(raw(pod)["metadata"]["uid"]).replace("-", "_")
        cgroup = (await node.cp.files.find("/sys/fs/cgroup/kubepods.slice", f"*{uid}*", kind=FileKind.DIRECTORY))[0]
        await node.wants_cores(cgroup)
        beside_pod = await node.cores(cgroup)
        await pod.delete()
        busybox = f"{node.settings['busybox']}/bin"
        await node.cp.succeed(
            f'systemd-run --unit={UNIT} --setenv=PATH={busybox} {busybox}/sh -c "{_spin(CORES, 600).replace("$", chr(92) + "$")}"'
        )
        await node.wants_cores(f"/sys/fs/cgroup/system.slice/{UNIT}.service")
        beside_service = await node.cores(f"/sys/fs/cgroup/system.slice/{UNIT}.service")
        await node.cp.units.stop(UNIT, wait=120)
    print(
        f"[nixkube] a build that wants every core got {alone:.2f} cores alone, {beside_pod[0]:.2f} beside a pod that got"
        f" {beside_pod[1]:.2f}, and {beside_service[0]:.2f} beside a service that got {beside_service[1]:.2f}"
    )
    for what, (builds, other) in (("pod", beside_pod), ("service", beside_service)):
        if builds > SHARE * other:
            raise MachineError(f"[cp] builds took {builds:.2f} cores that a {what} wanted; it got {other:.2f}")


async def _check_memory(node: _Node) -> None:
    await node.cp.succeed(
        "mkswap -q /dev/disk/by-id/virtio-swap; swapon /dev/disk/by-id/virtio-swap;"
        " head -c 700M /dev/urandom > /mnt/other/read"
    )
    # Idle memory, which the kernel swaps out first, and page cache in use, which makes it do so.
    idle = "(head -c 300M /dev/zero; sleep 3600) | tail -c 300M"
    reads = "while :; do cat /mnt/other/read > /dev/null; sleep 0.2; done"
    await node.cp.succeed(f"systemd-run --unit={UNIT}-idle /bin/sh -c '{idle}'")
    await node.cp.succeed(f"systemd-run --unit={UNIT} /bin/sh -c '{reads}'")
    await anyio.sleep(10)
    idle_taken = await _taken_from_pods(node)
    await anyio.sleep(5)
    idle_taken = await _taken_from_pods(node) - idle_taken
    before, taken = await node.swapped_out(), await _taken_from_pods(node)
    code, said = await node.build(
        "eats", "(head -c 3000m /dev/zero; sleep 60) | tail -c 3000m > /dev/null; echo > $out"
    )
    tmpfs, _ = await node.build("fills", "head -c 700m /dev/zero > /dev/shm/x; sleep 3; echo > $out")
    # Not with a cancelled client: its build would go on.
    async with anyio.create_task_group() as building:
        building.start_soon(
            node.build, "files", "for i in 1 2 3 4 5; do head -c 300m /dev/zero > x; sleep 3; done; echo > $out"
        )
        try:
            await node.swaps(HELD, 30)
        except MachineError as error:
            held = str(error)
        else:
            held = ""
    await anyio.sleep(5)
    swapped, taken = await node.swapped_out() - before, await _taken_from_pods(node) - taken
    for unit in (UNIT, f"{UNIT}-idle"):
        await node.cp.units.stop(unit, wait=120)
    await node.cp.succeed("swapoff -a")
    print(
        f"[nixkube] a build that eats ended with {code}, one on tmpfs with {tmpfs}; {swapped} MiB of other work swapped out"
    )
    print(
        f"[nixkube] node-memory took {idle_taken} MiB from the pods in 5 s with no build, and {taken} MiB while they ran"
    )
    if idle_taken:
        raise MachineError(f"[cp] pods lost {idle_taken} MiB of page cache with no build")
    if swapped:
        raise MachineError(f"[cp] builds had {swapped} MiB of other work swapped out:\n{said}")
    if held:
        raise MachineError(f"[cp] the kernel may swap while a build writes files: {held}")
    await node.swaps(NODES_OWN, 60)


async def _taken_from_pods(node: _Node) -> int:
    """What requests to free memory took from all pods, the builder among them, in MiB. nixidae/nixidae#2408."""
    said = await node.cp.files.read_text("/sys/fs/cgroup/kubepods.slice/memory.stat")
    return int(dict(line.split() for line in said.splitlines())["pgsteal_proactive"]) * 4096 >> 20


async def _check_killed(node: _Node) -> None:
    """The next container of the builder gives the node its value back."""
    async with anyio.create_task_group() as building:
        building.start_soon(node.build, "sleeps", "sleep 20; echo > $out")
        try:
            await node.swaps(HELD, 30)
        except MachineError as error:
            held = str(error)
        else:
            held = ""
            for pid in (await node.cp.files.read_text(f"{node.builds}/../pynixd/cgroup.procs")).split():
                await node.cp.proc.signal(int(pid), signal.SIGKILL)
    if held:
        raise MachineError(f"[cp] a builder with a build holds no setting: {held}")
    await node.swaps(NODES_OWN, 180)
    print("[nixkube] a builder that was killed with a build left the node its own settings")


async def _check_killed_for_good(node: _Node) -> None:
    """The node pod gives the node its values back, where no builder follows. nixidae/nixidae#2369."""
    daemon_set = await DaemonSet.get(NAME, namespace=NAMESPACE, api=node.api)
    manifest = json.loads(json.dumps(raw(daemon_set)))
    held = ""
    async with anyio.create_task_group() as building:
        building.start_soon(node.build, "orphan", "sleep 20; echo > $out")
        try:
            await node.swaps(HELD, 30)
        except MachineError as error:
            held = str(error)
        else:
            await daemon_set.delete(propagation_policy="Orphan")
            # Stopped, it cannot write them back at SIGTERM either.
            pids = [p["pid"] for p in await node.cp.proc.find() if "pynixd-nixkube-node-memory" in p["cmdline"]]
            for pid in pids:
                await node.cp.proc.signal(pid, signal.SIGSTOP)
            await node.builder.delete(grace_period=0)
            if not pids:
                held = "no process of node-memory runs"
    if held:
        raise MachineError(f"[cp] a builder with a build holds no setting: {held}")
    try:
        await node.swaps(NODES_OWN, 60)
    finally:
        del manifest["status"]
        manifest["metadata"] = {
            name: manifest["metadata"][name]
            for name in ("name", "namespace", "labels", "annotations")
            if name in manifest["metadata"]
        }
        again = DaemonSet(manifest, api=node.api)
        await again.create()
    print("[nixkube] a builder that was killed for good left the node its own settings")
    await wait_rolled_out(again, node.cp)


async def _limit(node: _Node) -> str:
    """`io.max` of the builds: a number of bytes, or `max` for none."""
    said = await node.cp.files.read_text(f"{node.builds}/io.max")
    return next((word[5:] for word in said.split() if word.startswith("wbps=")), "max")


async def _limits(node: _Node, seconds: float) -> AsyncIterator[str]:
    with anyio.move_on_after(seconds):
        while True:
            yield await _limit(node)
            await anyio.sleep(0.5)


async def _syncs(node: _Node, name: str) -> tuple[float, float]:
    """The time of an `fsync` of the service, in ms, over what it did in *name*: the median, and what nine of ten took."""
    times = sorted(int(line) for line in (await node.cp.files.read_text(f"/run/{name}")).splitlines())
    return times[len(times) // 2] / 1e6, times[len(times) * 9 // 10] / 1e6


def _service(name: str) -> str:
    times = f"s=$(date +%s%N); sync /mnt/other/log; e=$(date +%s%N); echo $((e - s)) >> /run/{name}"
    script = f"while :; do echo x >> /mnt/other/log; {times}; sleep 0.02; done".replace("$", "\\$")
    return f'systemd-run --unit={UNIT} --setenv=PATH=$PATH /bin/sh -c "{script}"'


async def _check_disk(node: _Node) -> None:
    await node.cp.succeed(_service("quiet"))
    await anyio.sleep(5)
    await node.cp.units.stop(UNIT, wait=120)
    quiet, quiet_long = await _syncs(node, "quiet")
    # It ends by itself: a client whose `exec` is cancelled goes on in its container, and so does its build.
    writes = (
        "end=$(($(date +%s) + 75)); while [ $(date +%s) -lt $end ]; do"
        " head -c 200m /dev/zero > x; sync x; rm x; done; echo > $out"
    )
    async with anyio.create_task_group() as building:
        building.start_soon(node.build, "writes", writes)

        async def free() -> tuple[bool, str]:
            limit = await _limit(node)
            return limit == "max", f"io.max is {limit}"

        await anyio.sleep(5)
        # The memory check read from this disk a moment ago.
        await until("a build alone on the disk has no limit", free, 30, node.cp)
        alone = [limit async for limit in _limits(node, 5)]
        await node.cp.succeed(_service("beside"))
        await anyio.sleep(2)
        beside = [limit async for limit in _limits(node, 10)]
        await node.cp.units.stop(UNIT, wait=120)
    slow, _ = await _syncs(node, "beside")
    held = [int(limit) >> 20 for limit in beside if limit != "max"]
    print(
        f"[nixkube] a build that writes had {alone.count('max')} of {len(alone)} looks without a limit when alone, and"
        f" {beside.count('max')} of {len(beside)} beside a service that syncs; then {min(held, default=0)} to"
        f" {max(held, default=0)} MiB/s. The service's sync took {quiet:.1f} ms alone, nine of"
        f" ten {quiet_long:.1f} ms at most, and {slow:.1f} ms beside it"
    )
    if alone.count("max") < len(alone) * 0.8:
        raise MachineError(f"[cp] a build alone on the disk is held back: {alone}")
    # On a fast disk the service may have nothing to wait for. On the disk of a busy host its syncs vary by themselves, and
    # pynixd holds builds only for a wait that is longer than the usual ones.
    if len(held) < len(beside) * 0.8 and slow > max(2, quiet_long):
        raise MachineError(f"[cp] a build is not held back beside a service that syncs in {slow:.1f} ms: {beside}")


async def _check_full(node: _Node) -> None:
    """Until the builder refuses the build. A build pod would try it next, on the node's own disk."""
    free = "df -P -m / | awk 'NR > 1 { print $4 }'"
    before = int((await node.cp.succeed(free)).stdout)

    async def held_back() -> tuple[bool, str]:
        log = await node.central_log()
        return "store_held_back_for_disk" in log, log[-1500:]

    async with anyio.create_task_group() as building:
        building.start_soon(node.build, "huge", "head -c 6000m /dev/zero > $out")
        await until("a build fills the builder's volume", held_back, 180, node.cp)
        building.cancel_scope.cancel()
    lost = before - int((await node.cp.succeed(free)).stdout)
    code, said = await node.build("after", "echo > $out")
    print(
        f"[nixkube] a build that filled the volume took {lost} MiB of the node's disk; the next build ended with {code}"
    )
    if code or lost > 500:
        raise MachineError(f"[cp] a full volume broke the builder or the node:\n{said}")


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    fetched = await central.exec(
        [*CENTRAL_NIX, "nix-store", "--realise", settings["busybox"]], container="pynixd", check=False
    )
    if fetched.returncode:
        raise MachineError(f"[cp] central has no busybox: {fetched.stderr.decode()}")
    # Each build has to run on `cp`, whose figures this reads.
    worker = await Node.get("worker", api=api)
    await worker.cordon()
    on_cp = api.get("pods", namespace=NAMESPACE, label_selector=SELECTOR, field_selector="spec.nodeName=cp")
    (builder,) = [pod async for pod in on_cp if isinstance(pod, Pod)]
    node = _Node(api, cp, settings, central, builder)

    async def registered() -> tuple[bool, str]:
        log = await pod_logs(central, "pynixd")
        return any("reverse_store_added" in line and builder.name in line for line in log.splitlines()), log[-2000:]

    await until(f"{builder.name} registers with central", registered, 120, cp)
    code, said = await node.build("first", "echo > $out")
    if code:
        raise MachineError(f"[cp] the first build failed:\n{said}")
    await node.find_builds()
    log = await pod_logs(builder, "pynixd") + await pod_logs(builder, "node-memory")
    off = ("memory_floor_may_swap", "memory_floor_keeps_cache", "machine_memory_unheard", "_yield_off", "swap_hold_off")
    if any(one in log for one in off):
        raise MachineError(f"[cp] the builder cannot move a limit:\n{log[-4000:]}")
    failed = []
    for check in (_check_cpu, _check_memory, _check_disk, _check_full, _check_killed, _check_killed_for_good):
        try:
            await check(node)
        except MachineError as error:
            failed.append(str(error))
    await worker.uncordon()
    if failed:
        raise MachineError("\n".join(failed))
