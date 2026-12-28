"""A privileged node builder that writes the store of its host (`nodeBuilders.hostStore`). nixidae/nixidae#2310.

- the host finds the output of a build valid, with nothing copied
- it offers `kvm` where the node has the device and not on the other node. A build that asks for it opens the device, and
  one that does not finds none
- a `uid-range` build is root over 65536 ids, with a `/sys` and a cgroup of its own, and sees no cgroup of the node
- a build sees its own processes alone, and no file of the node or of the pod
- no build leaves the sandbox: not by `__noChroot`, and not by a client's `sandbox` or `sandbox-paths`, through central or as
  root at the builder's own socket
- the builder deletes nothing for any client: a root of the host whose target it does not see stays, with its path
- while a build runs the host's collector leaves its input, and an update starts the next builder, which gives its builds
  other ids
- a build that fails with directories closed to it leaves nothing, in the build directories or in the host's store
- a node whose host has another `start-id` gets no builder, until the values agree
- a builder that is killed leaves no process and no mount of its build, and the next one builds
"""

from __future__ import annotations

import json
import re
import secrets
import signal
from typing import TYPE_CHECKING, Final

import anyio
from kr8s.asyncio.objects import DaemonSet, Node, Pod
from nixkube_uml import NAMESPACE, Settings, cluster, logs as pod_logs, raw, sleepers
from vivarium_k8s import until, wait_rolled_out
from vivarium_runner import Machine, MachineError, Machines

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    import kr8s.asyncio

NAME: Final = "nixkube-node-builder"
SELECTOR: Final = "app.kubernetes.io/component=node-builder"
NODE_SELECTOR: Final = "app.kubernetes.io/component=node"
BUILDER_LABEL: Final = "nixkube/host-builder"
NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
IDS: Final = 65536
UPDATE_SECONDS: Final = 601
"""The build whose builder is replaced waits so long, unless the test ends its `sleep`. A number of its own: a process
tells its build by it."""
KILL_SECONDS: Final = 307
HIDDEN: Final = "/root/hidden-from-the-builder"
"""A root of the host outside its store, as `/run/current-system` and each `result` link are."""
REPORT: Final = (
    "say() { echo $1=$2; echo $1=$2 >> $out; };"
    " if (exec 3<>/dev/kvm) 2> /dev/null; then say kvm open; elif test -e /dev/kvm; then say kvm refused;"
    " else say kvm absent; fi;"
    " seen=none; for f in /etc/ssh-key /nixkube /var/run/secrets /etc/kubernetes /nix/var/nix/db; do"
    " test -e $f && seen=$f; done; say files $seen;"
    " foreign=none; for p in /proc/[0-9]*; do"
    " if tr '\\\\0' ' ' < $p/cmdline 2> /dev/null | grep -qE '[p]ynixd-nixkube|[c]ontainerd|[k]ubelet|[s]ystemd'; then"
    " foreign=$p; fi; done; say processes $foreign;"
    " set -- $(cat /proc/self/uid_map); say ids $3; say inside $1; say outside $2;"
    " test -d /sys/kernel && say sys yes || say sys no;"
    " if ! { mkdir -p cg && mount -t cgroup2 none cg 2> /dev/null; }; then say cgroup none;"
    " elif test -e cg/kubepods.slice || test -e cg/kubepods; then say cgroup node;"
    " elif mkdir cg/own 2> /dev/null; then say cgroup own; else say cgroup closed; fi;"
    " touch f; chown 1000:1000 f 2> /dev/null && say chown yes || say chown no; rm f"
)
"""The brackets keep the pattern from the command line of the script itself."""
PLAIN: Final = {"kvm": "absent", "files": "none", "processes": "none"}


async def _builders(api: kr8s.asyncio.Api, node: str) -> list[Pod]:
    """The builders on *node* that are not on their way out."""
    return [
        pod
        async for pod in api.get("pods", namespace=NAMESPACE, label_selector=SELECTOR)
        if isinstance(pod, Pod)
        and raw(pod)["spec"].get("nodeName") == node
        and not raw(pod)["metadata"].get("deletionTimestamp")
    ]


async def _builder(api: kr8s.asyncio.Api, node: str = "cp") -> Pod:
    found = await _builders(api, node)
    if len(found) != 1:
        raise MachineError(f"[{node}] {len(found)} node builders, not one")
    return found[0]


async def _registered(central: Pod, builder: Pod, cp: Machine) -> None:
    async def check() -> tuple[bool, str]:
        log = await pod_logs(central, "pynixd")
        return any("reverse_store_added" in line and builder.name in line for line in log.splitlines()), log[-2000:]

    await until(f"{builder.name} registers with central", check, 120, cp)


def _expression(settings: Settings, script: str, attributes: str = "") -> str:
    busybox = f'"${{builtins.storePath "{settings["busybox"]}"}}/bin'
    escaped = script.replace("$", "\\$").replace('"', '\\"')
    return (
        f'derivation {{ name = "report-{secrets.token_hex(3)}"; system = builtins.currentSystem;'
        f' builder = {busybox}/sh"; args = [ "-c" "{escaped}" ]; PATH = {busybox}"; {attributes} }}'
    )


async def _build(server: Pod, expression: str, options: Sequence[str] = ()) -> tuple[int, str]:
    """Build *expression* as root at the socket of *server*: a trusted client of central, or of the builder itself."""
    done = await server.exec(
        [*NIX, "nix-build", "--no-out-link", *options, "--expr", expression], container="pynixd", check=False
    )
    said = done.stdout.decode() + done.stderr.decode()
    print(f"[nixkube] {server.name} {list(options)}: exit {done.returncode}\n{said}", flush=True)
    return done.returncode, said


async def _report(
    server: Pod, settings: Settings, features: Collection[str] = (), options: Sequence[str] = ()
) -> dict[str, str]:
    requires = f"requiredSystemFeatures = builtins.fromJSON ''{json.dumps(sorted(features))}'';"
    code, said = await _build(server, _expression(settings, REPORT, requires), options)
    if code:
        raise MachineError(f"a build that asks for {sorted(features)} with {list(options)} failed:\n{said}")
    pairs = dict(line.split("=", 1) for line in said.splitlines() if re.fullmatch(r"\w+=\S*", line))
    return {**pairs, "out": _output(said)}


def _output(said: str) -> str:
    return next(line for line in reversed(said.splitlines()) if re.fullmatch(r"/nix/store/\S+", line))


def _expect(what: str, report: dict[str, str], wanted: dict[str, str]) -> list[str]:
    return [
        f"{what}: {key} is {report.get(key)}, not {value}" for key, value in wanted.items() if report.get(key) != value
    ]


async def _check_features(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    wrong = []
    for node, has in (("cp", True), ("worker", False)):
        log = await pod_logs(await _builder(api, node), "pynixd")
        probed = [line for line in log.splitlines() if "store_probed" in line]
        print(f"[nixkube] {node} offers {probed}", flush=True)
        if not probed or ("kvm" in probed[-1]) is not has or "uid-range" not in probed[-1]:
            wrong.append(f"{node} offers the wrong features: {probed}")
        if "memory_floor_on" not in log or "build_cgroups_off" in log:
            wrong.append(f"the builder on {node} does not limit its builds")
    plain = await _report(central, settings)
    wrong += _expect("a plain build", plain, PLAIN)
    # The host's own Nix, at the host's own database.
    held = await cp.execute(f"env -u NIX_REMOTE nix-store --store local --check-validity {plain['out']}")
    if held.returncode:
        wrong.append(f"the host does not find {plain['out']} valid: {held.stdout}{held.stderr}")
    wrong += _expect("kvm", await _report(central, settings, ["kvm"]), {**PLAIN, "kvm": "open"})
    whole = {"kvm": "open", "ids": str(IDS), "inside": "0", "sys": "yes", "cgroup": "own", "chown": "yes"}
    wrong += _expect("kvm and uid-range", await _report(central, settings, ["kvm", "uid-range"]), {**PLAIN, **whole})
    return wrong


async def _check_refused(server: Pod, settings: Settings) -> list[str]:
    """Central asks each builder before it gives the refusal, and waits for one on a cordoned node with no end
    (nixidae/nixidae#2343). So no node is cordoned here."""
    code, said = await _build(server, _expression(settings, "echo ran > $out", "__noChroot = true;"))
    if not code or "__noChroot" not in said:
        return [f"at {server.name} a __noChroot build ended with {code}, and not with the refusal that names it"]
    return []


async def _check_sandbox(server: Pod, settings: Settings) -> list[str]:
    """What got out of the sandbox."""
    wrong = []
    for option in (("sandbox", "false"), ("sandbox", "relaxed"), ("extra-sandbox-paths", "/dev/kvm")):
        report = await _report(server, settings, options=("--option", *option))
        wrong += _expect(f"at {server.name} with the client's {option[0]} = {option[1]}", report, PLAIN)
    return wrong


async def _build_directories(builder: Pod) -> list[str]:
    return (await builder.exec(["ls", "-A", "/build/nix"], container="pynixd")).stdout.decode().split()


async def _check_leaves_nothing(cp: Machine, builder: Pod, central: Pod, settings: Settings) -> list[str]:
    leave = "for d in $out left; do mkdir -p $d/in; echo x > $d/in/file; chmod 000 $d/in; chmod 500 $d; done; exit 1"
    code, said = await _build(central, _expression(settings, leave))
    name = re.search(r"/nix/store/\w+-(report-\w+)\.drv", said)
    if code == 0 or "exit code 1" not in said or name is None:
        return [f"the build that fails with a closed directory did not fail by itself: {said[-1000:]}"]
    listed = (await cp.succeed(f"ls -d /nix/store/*-{name[1]}* 2> /dev/null; true")).stdout.split()
    # A failed build keeps the lock file of its output, as Nix's does.
    left = [path for path in listed if not path.endswith((".drv", ".lock"))]
    left += await _build_directories(builder)
    return [f"a failed build left {left}"] if left else []


async def _check_collects_nothing(cp: Machine, builder: Pod) -> list[str]:
    """The builder does not see `HIDDEN`, so the root looks stale to it and the path dead."""
    await cp.succeed("echo held > /tmp/held")
    path = (await cp.succeed("nix-store --add /tmp/held")).stdout.strip()
    await cp.succeed(f"nix-store --add-root {HIDDEN} --realise {path}")
    system = await cp.files.read_link("/run/current-system")
    wrong = []
    for arguments in (["--gc"], ["--gc", "--print-roots"], ["--delete", path]):
        done = await builder.exec([*NIX, "nix-store", *arguments], container="pynixd", check=False)
        said = done.stdout.decode() + done.stderr.decode()
        lists = "--print-roots" in arguments
        if (done.returncode == 0) is not lists or (not lists and "another process collects it" not in said):
            wrong.append(f"nix-store {arguments} at the builder ended with {done.returncode}: {said[-500:]}")
    for held in (path, system):
        if (await cp.execute(f"nix-store --check-validity {held}")).returncode:
            wrong.append(f"{held} is gone from the host")
    if HIDDEN not in (await cp.succeed("nix-store --gc --print-roots")).stdout:
        wrong.append(f"the host's root {HIDDEN} is gone")
    print(f"[nixkube] the builder deleted nothing: {path}, {system}", flush=True)
    return wrong


async def _running(cp: Machine, seconds: int) -> None:
    async def runs() -> tuple[bool, str]:
        return bool(await sleepers(cp, seconds)), "its sleep does not run"

    await until(f"the build of {seconds} s runs", runs, 60, cp)


async def _check_update(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    """Replace the builder while a build runs, and have the host collect that build's input."""
    wrong: list[str] = []
    text = f"input {secrets.token_hex(6)}"
    script = f"set -- $(cat /proc/self/uid_map); echo first=$2; sleep {UPDATE_SECONDS}; cat $input; cat $input > $out"
    needs = f'input = builtins.toFile "input" "{text}"; requiredSystemFeatures = [ "uid-range" ];'
    old = await _builder(api)
    first: list[tuple[int, str]] = []

    async def run() -> None:
        first.append(await _build(central, _expression(settings, script, needs)))

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        await _running(cp, UPDATE_SECONDS)
        found = (await cp.succeed("ls -d /nix/store/*-input")).stdout.split()
        kept = await cp.execute(f"nix-store --delete {' '.join(found)} 2>&1")
        if kept.returncode == 0:
            wrong.append(f"the host's collector took the input of a build: {kept.stdout}")
        daemonset = await DaemonSet.get(NAME, namespace=NAMESPACE, api=api)
        restarted = {"nixkube.test/restarted": secrets.token_hex(4)}
        await daemonset.patch({"spec": {"template": {"metadata": {"annotations": restarted}}}})

        async def replaced() -> tuple[bool, str]:
            names = [pod.name for pod in await _builders(api, "cp")]
            return len(names) == 1 and names[0] != old.name, f"the builders are {names}"

        # The DaemonSet replaces one node's builder after the other's: 125 s for both on a loaded host.
        await until("the next builder takes over", replaced, 300, cp)
        await _registered(central, await _builder(api), cp)
        second = await _report(central, settings, ["uid-range"])
        waits = await sleepers(cp, UPDATE_SECONDS)
        if not waits:
            wrong.append("the first build ended before the second one ran, so this says nothing of the two")
        for pid in waits:
            await cp.proc.signal(pid, signal.SIGTERM)
    code, said = first[0]
    if code or text not in said:
        wrong.append(f"the build under the update ended with {code}: {said[-1000:]}")
    ids = re.findall(r"first=(\d+)", said)
    if not ids or ids[0] == second["outside"]:
        wrong.append(f"two builders gave their builds the ids from {ids} and {second['outside']}")
    print(f"[nixkube] ids of the two builders: {ids}, {second['outside']}", flush=True)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    return wrong


async def _check_killed(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    wrong: list[str] = []
    before = (await cp.files.read_text("/proc/1/mountinfo")).splitlines()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_build, central, _expression(settings, f"sleep {KILL_SECONDS}; echo > $out"), ())
        await _running(cp, KILL_SECONDS)
        were = await _build_directories(await _builder(api))
        # The container's first process: its end is the container's.
        ours = [p["pid"] for p in await cp.proc.find() if "pynixd-nixkube-builder" in p["cmdline"]]
        await cp.proc.signal(min(ours), signal.SIGKILL)
        was = set(await sleepers(cp, KILL_SECONDS))

        async def ended() -> tuple[bool, str]:
            left = was & set(await sleepers(cp, KILL_SECONDS))
            return not left, f"processes of the build that still run: {left}"

        await until("the build of the killed builder ends", ended, 30, cp)
        tg.cancel_scope.cancel()
    after = (await cp.files.read_text("/proc/1/mountinfo")).splitlines()
    if left := [line for line in after if ".chroot" in line or "/build/nix" in line]:
        wrong.append(f"the killed builder left mounts on the node: {left}")
    print(f"[nixkube] mounts of the node: {len(before)} before, {len(after)} after", flush=True)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    wrong += _expect("after the kill", await _report(central, settings), PLAIN)
    # The restarted container has the volume of the killed one.
    left = await _build_directories(await _builder(api))
    if left or not were:
        wrong.append(f"the build directories were {were} at the kill, and are {left} after the next start")
    return wrong


async def _check_ids(api: kr8s.asyncio.Api, vms: Machines) -> None:
    """Give worker's host another `start-id`, restart its node pod, and put the host back."""
    cp, worker = vms.cp, vms.worker
    conf, kept = "/etc/nix/nix.conf", "/etc/nix/nix.conf.kept"

    async def restart_node_pod() -> None:
        async for pod in api.get("pods", namespace=NAMESPACE, label_selector=NODE_SELECTOR):
            if isinstance(pod, Pod) and raw(pod)["spec"].get("nodeName") == "worker":
                await pod.delete()

    async def serves(*, wanted: bool) -> None:
        async def check() -> tuple[bool, str]:
            label = raw(await Node.get("worker", api=api))["metadata"]["labels"].get(BUILDER_LABEL)
            names = [pod.name for pod in await _builders(api, "worker")]
            return (label == "true") is wanted and bool(names) is wanted, f"the label is {label}, the builders {names}"

        await until(f"worker has {'a' if wanted else 'no'} node builder", check, 240, cp)

    await serves(wanted=True)
    # A NixOS host's file is a link into its store: a copy with one line more takes its place.
    await worker.succeed(f"mv {conf} {kept} && cp -L {kept} {conf} && echo 'start-id = 1000000' >> {conf}")
    try:
        await restart_node_pod()
        await serves(wanted=False)
    finally:
        await worker.succeed(f"rm {conf} && mv {kept} {conf}")
    await restart_node_pod()
    await serves(wanted=True)
    print("[nixkube] worker had no node builder while its host had another start-id", flush=True)


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    await central.exec([*NIX, "nix-store", "--realise", settings["busybox"]], container="pynixd")
    builder = await _builder(api)
    await _registered(central, builder, cp)
    await _registered(central, await _builder(api, "worker"), cp)
    wrong = await _check_refused(central, settings) + await _check_refused(builder, settings)
    worker = await Node.get("worker", api=api)
    await worker.cordon()
    try:
        wrong += await _check_features(api, cp, central, settings)
        wrong += await _check_sandbox(central, settings)
        wrong += await _check_sandbox(builder, settings)
        wrong += await _check_leaves_nothing(cp, builder, central, settings)
        wrong += await _check_collects_nothing(cp, builder)
        wrong += await _check_update(api, cp, central, settings)
        wrong += await _check_killed(api, cp, central, settings)
    finally:
        await worker.uncordon()
    await _check_ids(api, vms)
    if wrong:
        raise MachineError("[cp] " + "\n".join(wrong))
