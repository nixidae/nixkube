"""The builder that stays on each node (`kubenix/node-builders.nix`). nixidae/nixidae#1544.

- its container has no privilege, and still bounds its builds: `memory.max` of their cgroup keeps the floor free, of the
  node's memory and of what the kubelet gives all pods, which is less
- it has only the capabilities that it names, and leaves nothing of a build that fails with a directory it may not write
- it writes no file of the node. The container beside it does, with no capability: it frees memory of the pods, and
  holds the settings of the kernel that keep them out of swap
- the file with the node's own settings, filled by that one, takes nothing from the node, and the next one starts with it
- central's build starts there, and no build pod runs
- a build reads neither the cluster's key nor the pod's API token, by their names or through a process of the pod
- no setting of a client, not even an administrator's, takes a build out of the sandbox, and a derivation that asks for it is
  refused
- a build reads no cgroup path of the node, and leaves no process when its client stops it
- the placeholder pod asks the scheduler for what the builds hold, and gives it back
- a build that eats memory without end is ended alone: no pod is evicted or loses a container. Central tries it in a build
  pod, whose limit ends it too
- a DaemonSet that replaces its pod while a build runs lets that build end: one build, no second try
- a builder that stays gives its old paths up when the disk fills, and keeps what it runs from
- a cordoned node gets no new build, and the build that runs there ends. With every node cordoned a build waits, its
  client reads why, and it runs after the uncordon
- a builder that is evicted from a cordoned node leaves after `nodeDrainSeconds`, not after its last build, which starts
  again and counts no failure
"""

from __future__ import annotations

import json
import re
import secrets
import signal
import time
from functools import partial
from typing import TYPE_CHECKING, Final

import anyio
from httpx_ws import WebSocketUpgradeError
from kr8s.asyncio.objects import DaemonSet, Node, Pod
from nixkube_uml import NAMESPACE, Settings, cluster, logs as pod_logs, raw, sleepers
from vivarium_k8s import until, wait_rolled_out
from vivarium_runner import Machine, MachineError, Machines

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    import kr8s.asyncio

CENTRAL_NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
NAME: Final = "nixkube-node-builder"
COMPONENT: Final = "node-builder"
ROOM: Final = "node-builder-room"
NODE_MEMORY: Final = "node-memory"
NODE_MEMORY_PROGRAM: Final = "pynixd-nixkube-node-memory"
RECLAIM: Final = "memory.reclaim"
BUILD_PODS: Final = "pynixd.nixidae.org/build=true"
FLOOR_MIB: Final = 1024
SLACK_MIB: Final = 200
BASE_MIB: Final = 1
HOLD_MIB: Final = 400
HOLD_SECONDS: Final = 25
EATER: Final = (
    "for i in 1 2 3 4 5 6 7 8; do (head -c 1024m /dev/zero; sleep 60) | tail -c 1024m > /dev/null & done; wait"
)
"""8 GiB on a node of 4. Not `tail /dev/zero`, whose one buffer the kernel refuses before the node is short."""
RESERVED_MIB: Final = 768
"""What the kubelet keeps for the system, as production nodes do. The guest's system uses less, so the pods meet their
common limit while the node still has memory free."""
KUBELET: Final = "/var/lib/kubelet/config.yaml"
SECRETS: Final = ("/etc/ssh-key/id_ed25519", "/var/run/secrets/kubernetes.io/serviceaccount/token")
"""The cluster's key and the token of the pod's account, which the builder's container holds."""
PRY: Final = (
    "look() { if cat $1 > /dev/null 2>&1; then echo saw $1; else echo missed $1; fi; };"
    f" for f in /etc/passwd {' '.join(SECRETS)}; do look $f; done;"
    " for p in /proc/[0-9]*; do"
    f" for f in {' '.join(SECRETS)}; do look $p/root$f; done;"
    " if grep -q PYNIXD_CONFIG $p/environ 2> /dev/null; then echo saw $p/environ; else echo missed $p/environ; fi;"
    " done; echo done > $out"
)
"""The sandbox shares the pod's process namespace and its ``/proc`` (pynixd's ``site.pid_namespace``), so it tries each
process too."""
CAPABILITIES: Final = {
    "CHOWN": 0,
    "DAC_OVERRIDE": 1,
    "FOWNER": 3,
    "SETGID": 6,
    "SETUID": 7,
    "NET_BIND_SERVICE": 10,
    "SETFCAP": 31,
}
"""Their bits, from ``linux/capability.h``."""
NODE_FILES: Final = "/run/nixkube/node"
SAVED: Final = f"{NODE_FILES}/swap-saved"
SAVED_BYTES: Final = 64 * 1024
FILL_MIB: Final = 8
OF_THE_POD: Final = "/nix/var/nix"
"""A directory of the builder's container that no sandbox has."""
LOOK: Final = (
    f"if [ -e {OF_THE_POD} ]; then echo saw the pod; else echo saw a sandbox; fi;"
    " if [ -e /asked-for/passwd ]; then echo saw the path; else echo saw no path; fi; echo > $out"
)
SETTINGS: Final[Mapping[str, Mapping[str, str]]] = {
    "no setting": {},
    "sandbox false": {"sandbox": "false"},
    "sandbox relaxed": {"sandbox": "relaxed"},
    "sandbox-paths": {"sandbox-paths": "/asked-for=/etc"},
    "extra-sandbox-paths": {"extra-sandbox-paths": "/asked-for=/etc"},
    "sandbox false and a path": {"sandbox": "false", "extra-sandbox-paths": "/asked-for=/etc"},
}
REFUSED: Final[Mapping[str, tuple[Mapping[str, str], str]]] = {
    "a derivation that wants no sandbox": ({"sandbox": "relaxed"}, "__noChroot = true;"),
    "a store in central's pod as builder": ({"builders": "/tmp/asked-for - - 1 1", "max-jobs": "0"}, ""),
    "a builder over SSH": ({"builders": "ssh-ng://root@127.0.0.1 - - 1 1", "max-jobs": "0"}, ""),
}
"""Client settings and an attribute of the derivation, for each build that nothing may run."""
STOPPED_SECONDS: Final = 3607
STOP_AFTER: Final = 15
"""When the client of a build ends. Long enough for its build to start."""
REPLACE_SECONDS: Final = 40
"""How long the build runs whose builder is replaced under it."""
BUILDS: Final = "nixkube.nixidae.org/builds"
CORDON_SECONDS: Final = 23
EVICT_SECONDS: Final = 47
"""Each a number of its own: a process tells its build by it."""
DRAIN_SECONDS: Final = 20
"""`nodeDrainSeconds` of ./node-builders.nix."""


async def _pods(api: kr8s.asyncio.Api, namespace: str, selector: str = "") -> list[Pod]:
    return [pod async for pod in api.get("pods", namespace=namespace, label_selector=selector) if isinstance(pod, Pod)]


async def _on_cp(api: kr8s.asyncio.Api, component: str) -> Pod:
    """The pod of *component* on `cp` that is not on its way out."""
    for pod in await _pods(api, NAMESPACE, f"app.kubernetes.io/component={component}"):
        manifest = raw(pod)
        if manifest["spec"].get("nodeName") == "cp" and not manifest["metadata"].get("deletionTimestamp"):
            return pod
    raise MachineError(f"[cp] no {component} runs on cp")


def _expression(settings: Settings, name: str, script: str, attributes: str = "") -> str:
    tools = f'"${{builtins.storePath "{settings["busybox"]}"}}/bin"'
    return (
        f'derivation {{ name = "{name}-{secrets.token_hex(3)}"; system = builtins.currentSystem;'
        f' builder = "${{builtins.storePath "{settings["busybox"]}"}}/bin/sh"; args = [ "-c" "{script}" ];'
        f" PATH = {tools}; {attributes} }}"
    )


async def _build(central: Pod, expression: str) -> tuple[int, str, float]:
    return await _build_as(central, expression, {})


async def _build_as(central: Pod, expression: str, options: Mapping[str, str], *before: str) -> tuple[int, str, float]:
    """A build whose client sends *options*, and runs under the command *before*."""
    began = time.monotonic()
    words = [word for name, value in options.items() for word in ("--option", name, value)]
    done = await central.exec(
        [*before, *CENTRAL_NIX, "nix-build", "--no-out-link", *words, "--expr", expression],
        container="pynixd",
        check=False,
    )
    return done.returncode, done.stdout.decode() + done.stderr.decode(), time.monotonic() - began


async def _build_pods(api: kr8s.asyncio.Api) -> set[str]:
    return {pod.name for pod in await _pods(api, NAMESPACE, BUILD_PODS)}


async def _watch_build_pods(api: kr8s.asyncio.Api, seen: set[str]) -> None:
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        if isinstance(pod, Pod):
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
    for pod in await _pods(api, "all"):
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


async def _reserve(cp: Machine, central: Pod) -> None:
    lines = (await cp.files.read_text(KUBELET)).splitlines()
    kept = [line for line in lines if not line.startswith("systemReserved")]
    await cp.files.write_text(KUBELET, "\n".join([*kept, f"systemReserved: {{memory: {RESERVED_MIB}Mi}}", ""]))
    await cp.units.restart("kubelet", wait=120)

    async def limited() -> tuple[bool, str]:
        pods, node = await _pods_limit_mib(cp), await _node_mib(cp)
        return pods <= node - RESERVED_MIB, f"all pods may use {pods} MiB of the node's {node}"

    async def answers() -> tuple[bool, str]:
        try:
            await central.exec(["true"], container="pynixd")
        except WebSocketUpgradeError as error:
            return False, str(error)
        return True, ""

    await until("the kubelet limits all pods together", limited, 60, cp)
    # A kubelet that just started answers 404 for the pods it has not read yet.
    await until("the kubelet knows central's pod", answers, 60, cp)


async def _node_mib(cp: Machine) -> int:
    return (await cp.memory.info())["MemTotal"] // 1024


async def _pods_limit_mib(cp: Machine) -> int:
    return int((await cp.files.read_text("/sys/fs/cgroup/kubepods.slice/memory.max")).rstrip("\n")) >> 20


async def _check_bounds(api: kr8s.asyncio.Api, cp: Machine) -> None:
    pod = await _on_cp(api, COMPONENT)
    context = raw(pod)["spec"]["containers"][0].get("securityContext", {})
    if context.get("privileged") or context.get("capabilities", {}).get("drop") != ["ALL"]:
        raise MachineError(f"[cp] the node builder asks for a privilege: {context}")
    # systemd writes a pod's uid with underscores.
    uid = str(raw(pod)["metadata"]["uid"]).replace("-", "_")
    find = f"find /sys/fs/cgroup -path '*{uid}*' -path '*/builds/memory.max' -exec cat {{}} +"
    limit = (await cp.succeed(find)).stdout.strip()
    if not limit.isdigit():
        raise MachineError(f"[cp] the builds have no memory limit: {limit!r}\n{await pod_logs(pod, 'pynixd')}")
    slice_ = "/sys/fs/cgroup/kubepods.slice"
    most, current = [int(await cp.files.read_text(f"{slice_}/memory.{one}")) >> 20 for one in ("max", "current")]
    stat = dict(line.split() for line in (await cp.files.read_text(f"{slice_}/memory.stat")).splitlines())
    cache = (int(stat["active_file"]) + int(stat["inactive_file"])) >> 20
    print(
        f"[nixkube] the node builder {pod.name} has no privilege, and its builds a limit of {int(limit) >> 20} MiB;"
        f" all pods hold {current - cache} of {most} MiB"
    )
    # Two samples of a node that is not still.
    if int(limit) >> 20 > most - (current - cache) - FLOOR_MIB + SLACK_MIB:
        raise MachineError("[cp] the builds may pass the limit that the kubelet sets for all pods")


async def _in(pod: Pod, script: str) -> str:
    done = await pod.exec(["/bin/sh", "-c", script], container="pynixd", check=False)
    said = done.stdout.decode() + done.stderr.decode()
    if done.returncode:
        raise MachineError(f"[cp] {script!r} failed in {pod.name}:\n{said}")
    return said


async def _check_capabilities(api: kr8s.asyncio.Api, settings: Settings, central: Pod) -> None:
    """The builder cleans up what a build user made, with the capabilities that its manifest names."""
    pod = await _on_cp(api, COMPONENT)
    named = raw(pod)["spec"]["containers"][0]["securityContext"]["capabilities"]["add"]
    status = await _in(pod, "cat /proc/1/status")
    held = int(re.findall(r"^CapBnd:\s*(\w+)", status, re.MULTILINE)[0], 16)
    if held != sum(1 << CAPABILITIES[name] for name in named):
        raise MachineError(f"[cp] the builder holds the capabilities {held:#x}, and names {named}")
    # In the build's directory and in its output, both of which pynixd takes away.
    leave = "for d in $out left; do mkdir -p $d/in; echo x > $d/in/file; chmod 000 $d/in; chmod 500 $d; done; exit 1"
    code, said, _ = await _build(central, _expression(settings, "leaves", leave))
    if code == 0 or "exit code 1" not in said:
        raise MachineError(f"[cp] the build that fails with a closed directory did not fail by itself:\n{said}")
    listed = await _in(pod, "ls -d /nix/var/nix/builds/* /nix/store/*-leaves-* 2> /dev/null; true")
    # A failed build keeps the lock file of its output, as Nix's does: only a build that registers one deletes it.
    left = [path for path in listed.split() if not path.endswith((".drv", ".lock"))]
    print(f"[nixkube] the node builder holds {held:#x}; a build that failed with closed directories left {left}")
    if left:
        raise MachineError(f"[cp] the builder could not take away what a failed build left:\n{left}")


async def _check_node_memory(api: kr8s.asyncio.Api) -> None:
    """Whoever writes the file chooses the amount, and may have every pod swapped out. nixidae/security#87."""
    pod = await _on_cp(api, COMPONENT)
    lines = (await _in(pod, "cat /proc/self/mountinfo")).splitlines()
    if mounted := [line for line in lines if RECLAIM in line or f" {NODE_FILES}/" in line]:
        raise MachineError(f"[cp] the builder may free memory of every pod, or write settings of the node:\n{mounted}")
    done = await pod.exec(["/nix/var/result/bin/cat", "/proc/1/status", "/proc/1/mountinfo"], container=NODE_MEMORY)
    said = done.stdout.decode()
    held = re.findall(r"^Cap(?:Prm|Eff|Bnd):\s*(\w+)", said, re.MULTILINE)
    written = [line for line in said.splitlines() if RECLAIM in line or f" {NODE_FILES}/" in line]
    log = await pod_logs(pod, NODE_MEMORY)
    print(f"[nixkube] the container that frees memory of all pods has the capabilities {held}: {log[-300:]}")
    if any(int(one, 16) for one in held) or len(held) != 3 or len(written) != 4:
        raise MachineError(f"[cp] {NODE_MEMORY} has other rights than four files:\n{said}")
    if "machine_memory_on" not in log or "memory_floor_may_swap" in log:
        raise MachineError(f"[cp] {NODE_MEMORY} frees nothing:\n{log[-3000:]}")
    # The builder says here that builds run, and that the node is short of the floor while they do.
    if "machine_memory_unheard" in (builder := await pod_logs(pod, "pynixd")):
        raise MachineError(f"[cp] the builder does not reach {NODE_MEMORY}:\n{builder[-3000:]}")


async def _check_saved_file(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    """Fill the file as a container that is not itself any more could, and end that container."""
    pod = await _on_cp(api, COMPONENT)
    tools = "/nix/var/result/bin"
    fill = f"PATH={tools}; head -c {FILL_MIB}m /dev/zero > {SAVED}; wc -c < {SAVED}"
    done = await pod.exec([f"{tools}/bash", "-c", fill], container=NODE_MEMORY, check=False)
    written = int(done.stdout.decode().split()[-1])
    if written > SAVED_BYTES:
        raise MachineError(f"[cp] {NODE_MEMORY} wrote {written} bytes to memory of the node through {SAVED}")

    async def restarts() -> int:
        await pod.refresh()
        (status,) = (one for one in raw(pod)["status"]["initContainerStatuses"] if one["name"] == NODE_MEMORY)
        return int(status["restartCount"])

    before = await restarts()
    (pid,) = [process["pid"] for process in await cp.proc.find() if NODE_MEMORY_PROGRAM in process["cmdline"]]
    await cp.proc.signal(pid, signal.SIGKILL)

    async def again() -> tuple[bool, str]:
        log = await pod_logs(pod, NODE_MEMORY)
        return await restarts() > before and "machine_memory_on" in log, f"{NODE_MEMORY} did not start again:\n{log}"

    await until(f"{NODE_MEMORY} starts again", again, 60, cp)
    code, said, _ = await _build(central, _expression(settings, "refilled", "echo > $out"))
    log = await pod_logs(pod, NODE_MEMORY)
    print(f"[nixkube] {NODE_MEMORY} wrote {written} bytes to its file and started again; a build then: exit {code}")
    if code or "swap_hold_saved_unreadable" not in log:
        raise MachineError(f"[cp] {NODE_MEMORY} did not start with a damaged file:\n{said}\n{log[-3000:]}")


async def _check_starts_here(api: kr8s.asyncio.Api, settings: Settings, central: Pod) -> None:
    before = await _build_pods(api)
    for attempt in ("first", "next"):
        code, said, seconds = await _build(central, _expression(settings, "small", "echo done > $out"))
        if code:
            raise MachineError(f"[cp] the {attempt} build on the node builder failed:\n{said}")
        print(f"[nixkube] the {attempt} small build took {seconds:.2f} s, from the request to central's store")
    if jobs := await _pods(api, NAMESPACE, "job-name"):
        started = [pod.name for pod in jobs if pod.name.startswith("nixkube-builder-")]
        if started:
            raise MachineError(f"[cp] central started builder Jobs beside the DaemonSet: {started}")
    if made := await _build_pods(api) - before:
        raise MachineError(f"[cp] a small build went to a build pod: {made}")


async def _check_request_follows(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    pod = await _on_cp(api, ROOM)
    script = f"(head -c {HOLD_MIB}m /dev/zero; sleep {HOLD_SECONDS}) | tail -c {HOLD_MIB}m > /dev/null; echo > $out"
    async with anyio.create_task_group() as building:
        building.start_soon(_build, central, _expression(settings, "holds", script))
        began = time.monotonic()
        await until(
            "the placeholder asks for its build's memory",
            partial(_asks, pod, lambda m: m >= BASE_MIB + HOLD_MIB),
            60,
            cp,
        )
        print(f"[nixkube] the placeholder asked for a build's memory after {time.monotonic() - began:.1f} s")
    began = time.monotonic()
    await until("the placeholder gives the memory back", partial(_asks, pod, lambda m: m == BASE_MIB), 90, cp)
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
    if "out of memory at its limit" not in said:
        raise MachineError(f"[cp] the build pod's limit did not end the build:\n{said}")
    if not pods - earlier:
        raise MachineError(f"[cp] the build that did not fit the node builder reached no build pod:\n{said}")


async def _check_collects(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    """Builds that fill the disk past the watermark: the old paths go, and the builder still has its own program."""
    pod = await _on_cp(api, COMPONENT)

    async def collected() -> tuple[bool, str]:
        # Each of these is on the disk twice: here, and in central's store.
        code, said, _ = await _build(central, _expression(settings, "fills", "head -c 120m /dev/urandom > $out"))
        if code:
            raise MachineError(f"[cp] a build failed while the disk filled:\n{said}")
        lines = [json.loads(line) for line in (await pod_logs(pod, "pynixd")).splitlines() if '"deleted"' in line]
        return sum(line["deleted"] for line in lines) > 0, f"{len(lines)} collections"

    await until("the node builder collects its garbage", collected, 180, cp)
    await anyio.sleep(12)  # two more looks at the disk, which stays over the target
    code, said, _ = await _build(central, _expression(settings, "after", "echo > $out"))
    await pod.refresh()
    restarts = sum(int(c["restartCount"]) for c in raw(pod)["status"]["containerStatuses"])
    log = await pod_logs(pod, "pynixd")
    print(f"[nixkube] the node builder collected its garbage; the build after it: exit {code}; restarts: {restarts}")
    if code or restarts or "gc_pass_failed" in log or "gc_settings_unreadable" in log:
        raise MachineError(f"[cp] the collection broke the builder:\n{said}\n{log[-3000:]}")


async def _check_replaced(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, central: Pod) -> None:
    old, room = await _on_cp(api, COMPONENT), await _on_cp(api, ROOM)
    result: list[tuple[int, str, float]] = []
    asked: list[int] = []

    async def build(watching: anyio.CancelScope) -> None:
        holds = f"(head -c {HOLD_MIB}m /dev/zero; sleep {REPLACE_SECONDS}) | tail -c {HOLD_MIB}m > /dev/null"
        script = f"echo began; {holds}; echo ended; echo > $out"
        result.append(await _build(central, _expression(settings, "outlives", script)))
        watching.cancel()

    async def watch_request() -> None:
        while True:
            asked.append(await _requests_mib(room))
            await anyio.sleep(0.5)

    async with anyio.create_task_group() as building, anyio.create_task_group() as watching:
        building.start_soon(build, watching.cancel_scope)
        await until(
            "the placeholder asks for the memory of the build that outlives its builder",
            partial(_asks, room, lambda m: m >= BASE_MIB + HOLD_MIB),
            60,
            cp,
        )
        watching.start_soon(watch_request)
        daemon_set = await DaemonSet.get(NAME, namespace=NAMESPACE, api=api)
        template = {"metadata": {"annotations": {"nodebuilders-phase": secrets.token_hex(3)}}}
        await daemon_set.patch({"spec": {"template": template}})

        async def second() -> tuple[bool, str]:
            new = await _on_cp(api, COMPONENT)
            return new.name != old.name, new.name

        await until("the next pod runs beside the old one", second, 120, cp)
    ((code, said, seconds),) = result
    began = len(re.findall(r"\bbegan\b", said))
    print(f"[nixkube] a build whose builder was replaced under it: exit {code}, {seconds:.1f} s, begun {began} times")
    if code or began != 1:
        raise MachineError(f"[cp] the build did not outlive its builder's replacement:\n{said}")
    print(f"[nixkube] meanwhile the placeholder asked for {min(asked)} to {max(asked)} MiB")
    if min(asked) < BASE_MIB + HOLD_MIB:
        raise MachineError(f"[cp] the scheduler lost sight of the leaving builder's {HOLD_MIB} MiB: {asked}")

    async def gone() -> tuple[bool, str]:
        return not await old.exists(), f"{old.name} is there"

    await until("the old pod leaves after its last build", gone, 60, cp)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)


async def _check_sees_no_secret(api: kr8s.asyncio.Api, settings: Settings, central: Pod) -> None:
    pod = await _on_cp(api, COMPONENT)
    for secret in SECRETS:
        held = await pod.exec(["/bin/sh", "-c", f"test -s {secret}"], container="pynixd", check=False)
        if held.returncode:
            raise MachineError(f"[cp] the builder's container has no {secret}, so a build that misses it says nothing")
    code, said, _seconds = await _build(central, _expression(settings, "pry", PRY))
    if code:
        raise MachineError(f"[cp] the build that looks for secrets failed:\n{said}")
    saw = re.findall(r"^saw (\S+)", said, re.MULTILINE)
    missed = re.findall(r"^missed (\S+)", said, re.MULTILINE)
    processes = {path.split("/")[2] for path in missed if path.startswith("/proc/")}
    print(
        f"[nixkube] a build on the node's builder saw {saw} and missed {len(missed)} paths of {len(processes)} processes"
    )
    if saw != ["/etc/passwd"] or not processes or not set(SECRETS) <= set(missed):
        raise MachineError(f"[cp] a build saw {saw}, which is not its sandbox's /etc/passwd alone:\n{said}")


async def _check_stays_in_sandbox(api: kr8s.asyncio.Api, settings: Settings, central: Pod) -> None:
    """A client on central's own socket, whose settings count as an administrator's. nixidae/security#100."""
    # Fails if the container lacks it: a build that misses it would then say nothing.
    await _in(await _on_cp(api, COMPONENT), f"test -e {OF_THE_POD}")
    faults = []
    for name, options in SETTINGS.items():
        code, said, _ = await _build_as(central, _expression(settings, "looks", LOOK), options)
        saw = set(re.findall(r"\bsaw (a sandbox|the pod|no path|the path)", said))
        warned = "enforce_sandbox" in said
        print(f"[nixkube] a build with {name}: exit {code}, saw {sorted(saw)}, its client warned: {warned}")
        if code or saw != {"a sandbox", "no path"} or warned != bool(options):
            faults.append(f"{name}:\n{said[-2500:]}")
    for name, (options, attributes) in REFUSED.items():
        code, said, seconds = await _build_as(central, _expression(settings, "refused", LOOK, attributes), options)
        print(f"[nixkube] {name}: exit {code} after {seconds:.1f} s")
        if code == 0 or re.search(r"\bsaw ", said) or "enforce_sandbox" not in said:
            faults.append(f"{name}:\n{said[-2500:]}")
    if faults:
        raise MachineError("[cp] a client's build is not held to the sandbox:\n" + "\n\n".join(faults))


async def _check_leaves_nothing(cp: Machine, settings: Settings, central: Pod) -> None:
    code, said, _ = await _build(
        central, _expression(settings, "cgroup", "echo cgroup=$(cat /proc/self/cgroup); echo > $out")
    )
    if code or not re.search(r"\bcgroup=0::/$", said, re.MULTILINE):
        raise MachineError(f"[cp] a build does not read / as its cgroup:\n{said}")
    script = f"sleep {STOPPED_SECONDS} & sleep {STOPPED_SECONDS}"
    async with anyio.create_task_group() as building:
        building.start_soon(
            _build_as,
            central,
            _expression(settings, "stopped", script),
            {},
            "timeout",
            "--signal=INT",
            str(STOP_AFTER),
        )

        async def both() -> tuple[bool, str]:
            pids = await sleepers(cp, STOPPED_SECONDS)
            return len(pids) == 2, f"its processes: {pids}"

        await until("the build that its client stops runs", both, STOP_AFTER, cp)
    ended = time.monotonic()

    async def none() -> tuple[bool, str]:
        pids = await sleepers(cp, STOPPED_SECONDS)
        return not pids, f"left: {pids}"

    await until("the stopped build leaves no process", none, 30, cp)
    print(f"[nixkube] a stopped build left no process {time.monotonic() - ended:.1f} s after its client ended")


async def _nodes(api: kr8s.asyncio.Api) -> list[Node]:
    return [node async for node in api.get("nodes") if isinstance(node, Node)]


async def _builds_noted(api: kr8s.asyncio.Api) -> dict[str, str | None]:
    """What central says of each node: the builds that run there, on a node that takes none."""
    return {node.name: raw(node)["metadata"].get("annotations", {}).get(BUILDS) for node in await _nodes(api)}


async def _builds_on(vms: Machines, seconds: int) -> list[str]:
    """The nodes that run a build which sleeps *seconds*, by the processes of each guest."""
    return [name for name in ("cp", "worker") if await sleepers(vms[name], seconds)]


async def _runs(vms: Machines, seconds: int) -> str:
    """The node of the build that sleeps *seconds*, once it runs."""

    async def one() -> tuple[bool, str]:
        return bool(await _builds_on(vms, seconds)), "no node runs it"

    await until(f"a build of {seconds} s runs", one, 60, vms.cp)
    return (await _builds_on(vms, seconds))[0]


async def _check_cordoned(api: kr8s.asyncio.Api, vms: Machines, settings: Settings, central: Pod) -> None:
    ended: dict[str, tuple[int, str, float]] = {}

    async def build(name: str, script: str) -> None:
        ended[name] = await _build(central, _expression(settings, name, script))

    before = await _build_pods(api)
    async with anyio.create_task_group() as building:
        building.start_soon(build, "runs", f"echo began; sleep {CORDON_SECONDS}; echo > $out")
        node = await _runs(vms, CORDON_SECONDS)
        for one in await _nodes(api):
            await one.cordon()

        async def noted() -> tuple[bool, str]:
            said = await _builds_noted(api)
            return said == {name: str(int(name == node)) for name in said}, str(said)

        await until("central counts the builds on each cordoned node", noted, 30, vms.cp)
        building.start_soon(build, "waits", "echo > $out")
        await anyio.sleep(5)
        if "waits" in ended:
            raise MachineError(f"[cp] a build started with every node cordoned:\n{ended['waits'][1]}")

        async def done() -> tuple[bool, str]:
            return "runs" in ended and set((await _builds_noted(api)).values()) == {"0"}, str(await _builds_noted(api))

        await until("the build that ran ends, and central says so", done, 90, vms.cp)
        if "waits" in ended:
            raise MachineError(f"[cp] a build started with every node cordoned:\n{ended['waits'][1]}")
        for one in await _nodes(api):
            await one.uncordon()
    code, said, _ = ended["runs"]
    if code or len(re.findall(r"\bbegan\b", said)) != 1:
        raise MachineError(f"[cp] a cordon did not leave the build that ran alone:\n{said}")
    code, said, seconds = ended["waits"]
    print(f"[nixkube] a build asked for with every node cordoned: exit {code}, {seconds:.1f} s with the uncordon")
    if code or "waits for a node" not in said:
        raise MachineError(f"[cp] the build did not wait, or its client did not read why:\n{said}")
    if made := await _build_pods(api) - before:
        raise MachineError(f"[cp] a build on a cordoned cluster went to a build pod: {made}")

    async def gone() -> tuple[bool, str]:
        said = await _builds_noted(api)
        return set(said.values()) == {None}, str(said)

    await until("central takes its count off the nodes", gone, 30, vms.cp)


async def _check_evicted(api: kr8s.asyncio.Api, vms: Machines, settings: Settings, central: Pod) -> None:
    result: list[tuple[int, str, float]] = []

    async def build() -> None:
        script = f"echo began; sleep {EVICT_SECONDS}; echo > $out"
        result.append(await _build(central, _expression(settings, "evicted", script)))

    async with anyio.create_task_group() as building:
        building.start_soon(build)
        name = await _runs(vms, EVICT_SECONDS)
        (node,) = [one for one in await _nodes(api) if one.name == name]
        (pod,) = [
            one
            for one in await _pods(api, NAMESPACE, f"app.kubernetes.io/component={COMPONENT}")
            if raw(one)["spec"].get("nodeName") == name
        ]
        await node.cordon()
        await pod.evict()
        began = time.monotonic()

        async def gone() -> tuple[bool, str]:
            return not await pod.exists(), f"{pod.name} is there"

        await until("the evicted builder leaves", gone, DRAIN_SECONDS + 40, vms.cp)
        left = time.monotonic() - began
        await node.uncordon()
    ((code, said, seconds),) = result
    tries = len(re.findall(r"\bbegan\b", said))
    print(
        f"[nixkube] a builder evicted from a cordoned node left after {left:.1f} s, and its build of {EVICT_SECONDS} s"
        f" ended after {seconds:.1f} s with exit {code}, begun {tries} times"
    )
    if left < DRAIN_SECONDS - 5:
        raise MachineError(f"[cp] the builder left its build before the limit of {DRAIN_SECONDS} s:\n{said}")
    if code or tries != 2 or "queued again" not in said:
        raise MachineError(f"[cp] the build did not start again:\n{said}")
    if "retrying" in said:
        raise MachineError(f"[cp] the eviction counted a failure of the build:\n{said}")


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    busybox = settings["busybox"]
    done = await central.exec([*CENTRAL_NIX, "nix-store", "--realise", busybox], container="pynixd", check=False)
    if done.returncode:
        raise MachineError(f"[cp] central has no busybox: {done.stderr.decode()}")
    pod = await _on_cp(api, COMPONENT)

    async def registered() -> tuple[bool, str]:
        log = await pod_logs(central, "pynixd")
        return any("reverse_store_added" in line and pod.name in line for line in log.splitlines()), log[-2000:]

    await until(f"{pod.name} registers with central", registered, 120, cp)
    # These read the figures of `cp`, so each of their builds has to run there.
    worker = await Node.get("worker", api=api)
    checks: list[Awaitable[None]] = [
        worker.cordon(),
        _reserve(cp, central),
        _check_bounds(api, cp),
        _check_capabilities(api, settings, central),
        _check_node_memory(api),
        _check_starts_here(api, settings, central),
        _check_stays_in_sandbox(api, settings, central),
        _check_leaves_nothing(cp, settings, central),
        _check_sees_no_secret(api, settings, central),
        _check_request_follows(api, cp, settings, central),
        _check_eater(api, cp, settings, central),
        _check_collects(api, cp, settings, central),
        _check_saved_file(api, cp, settings, central),
        _check_replaced(api, cp, settings, central),
        worker.uncordon(),
        _check_cordoned(api, vms, settings, central),
        _check_evicted(api, vms, settings, central),
    ]
    for check in checks:
        await check
