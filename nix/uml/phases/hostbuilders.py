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
- the builds run below a unit of the node, and keep their limits over a daemon-reload. One without memory ends alone. With
  the unit stopped, they end, their client hears of it, and the builder does not start
- the host's collector and the node pod's leave the input and the unfinished output of a build, take what is dead, and no
  build beside them loses a path
- a build that each open builder failed for a full disk ends at once, with the builder's error, also beside a cordoned one
- a reserved node gets only the builds that ask for it, and no other build waits for it
- while a build runs the node swaps only as its last resort, and its own settings come back, also after pynixd, the container
  that holds them or the whole pod is killed
- a restart of central ends the build that runs, which leaves nothing on the node, and the same builders register again
"""

from __future__ import annotations

import json
import re
import secrets
import shlex
import signal
import time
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
RESERVED: Final = "nixkube.nixidae.org/reserved"
NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
IDS: Final = 65536
UPDATE_SECONDS: Final = 601
"""The build whose builder is replaced waits so long, unless the test ends its `sleep`. A number of its own: a process
tells its build by it."""
KILL_SECONDS: Final = 307
BEHIND_SECONDS: Final = 611
HUNGRY_SECONDS: Final = 613
COLLECT_SECONDS: Final = 617
SWAP_SECONDS: Final = 619
RESTART_SECONDS: Final = 631
LOST_SECONDS: Final = 90
"""More than the 60 s of unanswered keepalives after which a builder gives up a central that said nothing."""
SWAP_FILES: Final = ("/proc/sys/vm/swappiness", "/sys/kernel/mm/lru_gen/enabled")
SWAP_HELD: Final = ("1", "0x0000")
SWAP_BACK_SECONDS: Final = 90
"""More than the 30 s for which a hold goes on after the last build, and a pod's new start."""
NODE_MEMORY: Final = "node-memory"
BUILDS_BESIDE: Final = 12
FAILS_SECONDS: Final = 90
CGROUPS: Final = "/sys/fs/cgroup"
UNIT: Final = "nixkube-builds.service"
"""`nix/uml/build-slice.nix`."""
SCHEMA: Final = "PynixdSchema"
"""pynixd's table with the version of its tables."""
HIDDEN: Final = "/root/hidden-from-the-builder"
"""A root of the host outside its store, as `/run/current-system` and each `result` link are."""
REPORT: Final = (
    "type grep > /dev/null || { echo no grep, no report; exit 1; };"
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

    await until(f"the build of {seconds} s runs", runs, 120, cp)


async def _end_again(cp: Machine, seconds: int) -> None:
    """End the build that central starts again after it lost the first one. The end of an ``exec`` does not end what it ran."""
    await _running(cp, seconds)
    for pid in await sleepers(cp, seconds):
        await cp.proc.signal(pid, signal.SIGTERM)


async def _clients_leave(cp: Machine, seconds: int) -> None:
    """End each client in central that still waits for the build of *seconds*. Central then drops the build."""
    clients = [p for p in await cp.proc.find() if "nix-build" in p["cmdline"] and f"sleep {seconds};" in p["cmdline"]]
    print(f"[nixkube] clients that still wait for the build of {seconds} s: {len(clients)}", flush=True)
    for client in clients:
        try:
            await cp.proc.signal(client["pid"], signal.SIGTERM)
        except MachineError:
            # It can end between the look and the signal.
            if client["pid"] in {p["pid"] for p in await cp.proc.find()}:
                raise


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
    # Not the DaemonSet: right after the kill, its status still says that the pod is ready.
    await _end_again(cp, KILL_SECONDS)
    # The restarted container has the volume of the killed one.
    stayed = set(were) & set(await _build_directories(await _builder(api)))
    if stayed or not were:
        wrong.append(f"the build directories were {were} at the kill, and {stayed} are there after the next start")
    wrong += _expect("after the kill", await _report(central, settings), PLAIN)
    return wrong


async def _check_schema(api: kr8s.asyncio.Api, cp: Machine, central: Pod) -> None:
    """A new builder leaves the step of an old database to the node pod, and is not ready until then."""
    old = await _builder(api)
    version = int(await _sql(cp, f"SELECT version FROM {SCHEMA}"))
    await _sql(cp, f"UPDATE {SCHEMA} SET version = {version - 1}")
    try:
        await old.delete()

        async def waits() -> tuple[bool, str]:
            new = [pod for pod in await _builders(api, "cp") if pod.name != old.name]
            states = raw(new[0])["status"].get("containerStatuses") if new else None
            # Its startup probe asks `/healthz`, so the kubelet does not restart it while it waits.
            if not states or not states[0].get("started"):
                return False, f"the new builder has not started: {states}"
            log = await pod_logs(new[0], "pynixd")
            return "waiting_for_schema" in log and not states[0]["ready"], f"{states}\n{log[-2000:]}"

        await until("the new builder waits for the schema and is not ready", waits, 120, cp)
        if (found := int(await _sql(cp, f"SELECT version FROM {SCHEMA}"))) != version - 1:
            raise MachineError(f"[cp] the builder made the schema step: version {found}")
    finally:
        await _sql(cp, f"UPDATE {SCHEMA} SET version = {version}")
    new = await _builder(api)
    await _registered(central, new, cp)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    if restarts := raw(await _builder(api))["status"]["containerStatuses"][0]["restartCount"]:
        raise MachineError(f"[cp] the builder that waited started {restarts + 1} times")
    print(f"[nixkube] the builder waited for version {version} of the schema", flush=True)


async def _sql(cp: Machine, statement: str) -> str:
    """Run *statement* on the database of the host's store, beside every pynixd that has it open."""
    done = await cp.succeed(f"sqlite3 -cmd '.timeout 20000' /nix/var/nix/db/db.sqlite {shlex.quote(statement)}")
    return done.stdout.strip()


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


async def _placed(cp: Machine, seconds: int) -> str:
    """The cgroup of the build that sleeps *seconds*, below `UNIT`."""
    pids = await sleepers(cp, seconds)
    path = (await cp.files.read_text(f"/proc/{pids[0]}/cgroup")).strip().removeprefix("0::")
    if not re.fullmatch(rf"/builds\.slice/{re.escape(UNIT)}/pynixd-[^/]+/build-[^/]+", path):
        raise MachineError(f"[cp] the build runs in {path}, not below {UNIT}")
    return f"{CGROUPS}{path}"


async def _limits(cp: Machine, build: str) -> dict[str, str]:
    """What holds *build* back. The memory limit moves with the free memory of the node, so only that it is below the
    slice's own."""
    ours = build.rpartition("/")[0]
    unit = ours.rpartition("/")[0]
    read = {
        "cpu.idle": f"{CGROUPS}/builds.slice/cpu.idle",
        "io.weight": f"{CGROUPS}/builds.slice/io.weight",
        "unit": f"{unit}/cgroup.subtree_control",
        "ours": f"{ours}/cgroup.subtree_control",
    }
    found = {name: (await cp.files.read_text(path)).strip() for name, path in read.items()}
    limit = (await cp.files.read_text(f"{ours}/memory.max")).strip()
    most = int(await cp.files.read_text(f"{CGROUPS}/builds.slice/memory.max"))
    return {**found, "memory": "limited" if limit != "max" and int(limit) < most else f"{limit} of {most}"}


async def _pynixd_cgroups(cp: Machine) -> set[str]:
    """What each pynixd made for its builds below `UNIT`."""
    return {name for name in await cp.files.names(f"{CGROUPS}/builds.slice/{UNIT}") if name.startswith("pynixd-")}


async def _holder_dies(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """systemd starts the unit again and removes what was in it, so the builder needs a cgroup of its own again."""
    was = await _pynixd_cgroups(cp)
    for pid in (await cp.files.read_text(f"{CGROUPS}/builds.slice/{UNIT}/holder/cgroup.procs")).split():
        await cp.proc.signal(int(pid), signal.SIGKILL)

    async def again() -> tuple[bool, str]:
        # One call: systemd can remove the directory between a check and a read.
        try:
            found = await _pynixd_cgroups(cp)
        except MachineError as error:
            return False, str(error)
        return bool(found) and not found & was, f"cgroups of pynixd: {was} before, {found} now"

    await until("the builder has a new cgroup after the unit's process died", again, 240, cp)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)


async def _check_behind(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    """The builds run below a unit of the node, and pynixd does not. nixidae/nixidae#2324."""
    wrong: list[str] = []
    ended: list[tuple[int, str]] = []

    async def run() -> None:
        ended.append(await _build(central, _expression(settings, f"sleep {BEHIND_SECONDS}; echo > $out")))

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        await _running(cp, BEHIND_SECONDS)
        build = await _placed(cp, BEHIND_SECONDS)
        before = await _limits(cp, build)
        wanted = {"cpu.idle": "1", "unit": "cpu io memory", "ours": "cpu io memory", "memory": "limited"}
        wrong += _expect("a build below the unit", before, wanted)
        pynixd = [p["pid"] for p in await cp.proc.find() if "pynixd-nixkube-builder" in p["cmdline"]]
        where = {await cp.files.read_text(f"/proc/{pid}/cgroup") for pid in pynixd}
        if not where or any("builds.slice" in path for path in where):
            wrong.append(f"pynixd runs in {where}")

        # What a switch to a system with another unit does. The kernel would take the limits with a controller.
        await cp.files.write_text(f"/run/systemd/system/{UNIT}.d/test.conf", "[Service]\nCPUWeight=50\n")
        await cp.units.daemon_reload()
        after = await _limits(cp, build)
        wrong += _expect("after a daemon-reload", after, before)
        if await _placed(cp, BEHIND_SECONDS) != build:
            wrong.append("a daemon-reload moved the build")

        # One build without memory. The limit on it alone keeps the rest of the node out of it.
        hungry = f"sleep {HUNGRY_SECONDS}; head -c 300000000 /dev/zero | tail -c 300000000 > /dev/null; echo > $out"
        async with anyio.create_task_group() as starved:
            starved.start_soon(_build, central, _expression(settings, hungry), ())
            await _running(cp, HUNGRY_SECONDS)
            other = await _placed(cp, HUNGRY_SECONDS)
            await cp.files.write_kernel(f"{other}/memory.max", "20000000")
            for pid in await sleepers(cp, HUNGRY_SECONDS):
                await cp.proc.signal(pid, signal.SIGTERM)

            async def gone() -> tuple[bool, str]:
                return not await cp.files.exists(other), f"{other} is there"

            await until("the build without memory ends", gone, 60, cp)
            await _end_again(cp, HUNGRY_SECONDS)
            starved.cancel_scope.cancel()
        if (state := await cp.units.state(UNIT)) != "active":
            wrong.append(f"after a build without memory the unit is {state}")
        if not await sleepers(cp, BEHIND_SECONDS):
            wrong.append("a build without memory ended another one")

        await cp.units.stop(UNIT)
        if left := await sleepers(cp, BEHIND_SECONDS):
            wrong.append(f"the unit stopped, and its build goes on: {left}")
        builder = await _builder(api)

        async def refuses() -> tuple[bool, str]:
            done = await cp.execute(f"cat /var/log/containers/{builder.name}_*pynixd-*.log | tail -c 4000")
            return "can read no cgroup" in done.stdout, done.stdout

        await until("the builder refuses to start without the unit", refuses, 120, cp)
        await cp.units.start(UNIT)
        await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)

        async def told() -> tuple[bool, str]:
            return bool(ended or await sleepers(cp, BEHIND_SECONDS)), "its client waits, and no build runs"

        # The builder says that its service stopped. The other node is cordoned, so the client hears that, and waits for
        # nothing: nixidae/nixidae#2343. Or the connection ends first, and the build waits for the builder.
        await until("the build under the stop of the unit ends or runs again", told, FAILS_SECONDS, cp)
        print(f"[nixkube] the build under the stop of the unit: {ended or 'started again'}", flush=True)
        if ended and "the service that holds the builds of this machine stopped" not in ended[0][1]:
            wrong.append(f"the stop of the unit ended the build, and its client does not hear why: {ended}")
        for seconds in (BEHIND_SECONDS, HUNGRY_SECONDS):
            await _clients_leave(cp, seconds)
        tg.cancel_scope.cancel()
    wrong += _expect("after the unit came back", await _report(central, settings), PLAIN)
    await _holder_dies(api, cp)
    return wrong + _expect("after the unit's process died", await _report(central, settings), PLAIN)


async def _builds(vm: Machine, pid: int) -> bool:
    return " /build " in await vm.files.read_text(f"/proc/{pid}/mountinfo")


async def _node_pod(api: kr8s.asyncio.Api, node: str) -> Pod:
    async for pod in api.get("pods", namespace=NAMESPACE, label_selector=NODE_SELECTOR):
        if isinstance(pod, Pod) and raw(pod)["spec"].get("nodeName") == node:
            return pod
    raise MachineError(f"[{node}] no node pod")


async def _check_collections(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    """Collect the node's store while the builder writes there: with the host's Nix, and with the node pod's pynixd."""
    wrong: list[str] = []
    node = await _node_pod(api, "cp")

    async def by_host() -> str:
        return (await cp.succeed("nix-store --gc 2>&1", timeout=300)).stdout

    async def by_pod() -> str:
        done = await node.exec(["sh", "-c", "pynixd gc --execute --socket $PYNIXD_UNIX_PATH"], container="nix-node")
        return done.stdout.decode()

    collectors = {"the host's Nix": by_host, "the node pod's pynixd": by_pod}

    async def built(script: str, text: str) -> str | None:
        """What is wrong with a build of *script* whose input holds *text*."""
        needs = f'input = builtins.toFile "held" "{text}";'
        code, said = await _build(central, _expression(settings, script, needs))
        return f"ended with {code}: {said[-1000:]}" if code or f"read {text}" not in said else None

    held = f"mkdir $out; cat $input > $out/first; sleep {COLLECT_SECONDS}; cat $input > $out/second;"
    held += " cmp $out/first $out/second && echo read $(cat $out/second)"

    async def hold(ends: list[str | None]) -> None:
        ends.append(await built(held, f"held {secrets.token_hex(6)}"))

    for name, collect in collectors.items():
        ends: list[str | None] = []
        async with anyio.create_task_group() as tg:
            tg.start_soon(hold, ends)
            await _running(cp, COLLECT_SECONDS)
            await cp.files.write_text("/tmp/dead", secrets.token_hex(6))
            dead = (await cp.succeed("nix-store --add /tmp/dead")).stdout.strip()
            said = await collect()
            print(f"[nixkube] {name} collects beside a build: {said[-300:]}", flush=True)
            if await cp.files.exists(dead):
                wrong.append(
                    f"{name} kept {dead}, which nothing holds, so its collection proves nothing: {said[-500:]}"
                )
            for pid in await sleepers(cp, COLLECT_SECONDS):
                await cp.proc.signal(pid, signal.SIGTERM)
        wrong += [f"the build beside a collection of {name} {end}" for end in ends if end]

    rounds = dict.fromkeys(collectors, 0)

    async def again(name: str) -> None:
        while True:
            await collectors[name]()
            rounds[name] += 1

    async with anyio.create_task_group() as tg:
        for name in collectors:
            tg.start_soon(again, name)
        for _ in range(BUILDS_BESIDE):
            text = f"beside {secrets.token_hex(6)}"
            if (end := await built("mkdir $out; cat $input > $out/text; echo read $(cat $out/text)", text)) is not None:
                wrong.append(f"a build beside collections without a pause {end}")
        tg.cancel_scope.cancel()
    print(f"[nixkube] {BUILDS_BESIDE} builds beside collections: {rounds}", flush=True)
    if not all(rounds.values()):
        wrong.append(f"a collector did not end one collection beside the builds: {rounds}")
    return wrong


async def _check_reserved(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    """A node with the label gets only the builds that ask for it, and nothing waits for it. nixidae/nixidae#2366."""
    wrong: list[str] = []
    on = {name: (await _builder(api, name)).name for name in ("cp", "worker")}

    async def reserve(name: str, *, reserved: bool) -> None:
        node = await Node.get(name, api=api)
        event = "node_reserved" if reserved else "node_not_reserved"

        async def seen() -> int:
            return sum(event in line and name in line for line in (await pod_logs(central, "pynixd")).splitlines())

        before = await seen()
        await node.patch({"metadata": {"labels": {RESERVED: "true" if reserved else None}}})

        async def check() -> tuple[bool, str]:
            return await seen() > before, event

        await until(f"central reads the label of {name}", check, 30, cp)

    async def goes(what: str, wants: str | None, asks: str | None = None) -> None:
        """A build that asks for the node *asks* runs on *wants*, or fails when that is ``None``."""
        requires = "" if asks is None else f'requiredSystemFeatures = [ "node-{asks}" ];'
        with anyio.move_on_after(FAILS_SECONDS):
            code, said = await _build(central, _expression(settings, "echo > $out", requires))
            good = code != 0 and "reserved node" in said if wants is None else code == 0 and on[wants] in said
            if not good:
                wrong.append(f"{what}, a build that asks for {asks} ended with {code}: {said[-1000:]}")
            return
        wrong.append(f"{what}, a build that asks for {asks} still waits after {FAILS_SECONDS} s")

    await goes("no node reserved", "worker", asks="worker")
    await reserve("cp", reserved=True)
    await goes("cp reserved", "worker")
    await goes("cp reserved", "cp", asks="cp")
    await reserve("worker", reserved=True)
    await goes("both reserved", None)
    await goes("both reserved", "worker", asks="worker")
    await reserve("cp", reserved=False)
    await goes("worker reserved", "cp")
    await reserve("worker", reserved=False)
    return wrong


async def _swap_settings(cp: Machine) -> tuple[str, ...]:
    return tuple([(await cp.files.read_text(path)).strip() for path in SWAP_FILES])


async def _own_swap_settings(cp: Machine) -> tuple[str, ...]:
    """What the node has without a build. The builder proves its features with one as it starts, so the settings can be held
    then. Two reads that agree, as one can fall into the kernel's change of lru_gen, bit by bit."""
    found: list[tuple[str, ...]] = []

    async def settled() -> tuple[bool, str]:
        found.append(await _swap_settings(cp))
        return len(found) > 1 and found[-1] == found[-2] != SWAP_HELD, f"they are {found[-1]}"

    await until("the node has settings of its own", settled, SWAP_BACK_SECONDS, cp)
    return found[-1]


async def _check_swap_settings(
    api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings, own: tuple[str, ...]
) -> list[str]:
    """While a build runs, the node swaps only as its last resort. Its *own* values come back, whatever is killed."""
    wrong: list[str] = []

    async def are(what: str, wanted: tuple[str, ...]) -> None:
        async def check() -> tuple[bool, str]:
            now = await _swap_settings(cp)
            return now == wanted, f"they are {now}"

        begun = time.monotonic()
        await until(f"{what}: {SWAP_FILES} are {wanted}", check, SWAP_BACK_SECONDS, cp)
        print(f"[nixkube] {what}: {wanted} after {time.monotonic() - begun:.0f} s", flush=True)

    await are("the builds before have ended", own)

    async def nothing() -> None:
        for pid in await sleepers(cp, SWAP_SECONDS):
            await cp.proc.signal(pid, signal.SIGTERM)

    async def restarts() -> int:
        found = raw(await _builder(api))["status"]["initContainerStatuses"]
        return next(int(one["restartCount"]) for one in found if one["name"] == NODE_MEMORY)

    async def kill_pynixd() -> None:
        for pid in [p["pid"] for p in await cp.proc.find() if "pynixd-nixkube-builder" in p["cmdline"]]:
            await cp.proc.signal(pid, signal.SIGKILL)

    async def signal_node_memory(number: signal.Signals) -> None:
        (pid,) = [p["pid"] for p in await cp.proc.find() if "pynixd-nixkube-node-memory" in p["cmdline"]]
        await cp.proc.signal(pid, number)

    async def kill_node_memory() -> None:
        await signal_node_memory(signal.SIGKILL)
        await nothing()

    async def delete_pod() -> None:
        await (await _builder(api)).delete(grace_period=0, force=True)

    async def kill_pod() -> None:
        # A deleted pod gets a SIGTERM also with no grace, and then restores the settings itself.
        await signal_node_memory(signal.SIGSTOP)
        await delete_pod()

    if count := await restarts():
        wrong.append(f"{NODE_MEMORY} started again {count} times before anything killed it")
    ends = {
        "the build ends": nothing,
        "pynixd is killed": kill_pynixd,
        f"{NODE_MEMORY} is killed": kill_node_memory,
        "the pod is deleted with no grace": delete_pod,
        "the pod is killed, and the next one comes": kill_pod,
    }
    for what, end in ends.items():
        async with anyio.create_task_group() as tg:
            tg.start_soon(_build, central, _expression(settings, f"sleep {SWAP_SECONDS}; echo > $out"), ())
            await _running(cp, SWAP_SECONDS)
            await are(f"a build runs, then {what}", SWAP_HELD)
            await end()
            await nothing()
            tg.cancel_scope.cancel()
        await _clients_leave(cp, SWAP_SECONDS)
        await are(what, own)
        await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    return wrong


async def _check_central_restart(api: kr8s.asyncio.Api, cp: Machine, central: Pod, settings: Settings) -> list[str]:
    """Delete central's pod while a node builder builds for it. The build is lost, and the builder is not."""
    wrong: list[str] = []
    here = 'requiredSystemFeatures = [ "node-cp" ];'
    builder, uid = await _builder(api), raw(central)["metadata"]["uid"]

    async with anyio.create_task_group() as tg:
        tg.start_soon(_build, central, _expression(settings, f"sleep {RESTART_SECONDS}; echo > $out", here), ())
        await _running(cp, RESTART_SECONDS)
        was = await _build_directories(builder)
        # Its client runs in the pod that goes, so nothing reads the end of the `exec`.
        tg.cancel_scope.cancel()
    if not await sleepers(cp, RESTART_SECONDS):
        wrong.append("the build ended before central went, so this says nothing of the restart")
    begun = time.monotonic()
    await central.delete()

    async def ended() -> tuple[bool, str]:
        left = await sleepers(cp, RESTART_SECONDS)
        return not left, f"processes of the lost build: {left}"

    await until("the build ends without central", ended, LOST_SECONDS, cp)
    print(f"[nixkube] the build ended {time.monotonic() - begun:.0f} s after central's pod was deleted", flush=True)

    async def back() -> tuple[bool, str]:
        found = [pod async for pod in api.get("pods", "pynixd-0", namespace=NAMESPACE)]
        pods = [pod for pod in found if isinstance(pod, Pod)]
        fresh = [pod for pod in pods if raw(pod)["metadata"]["uid"] != uid]
        return bool(fresh) and await fresh[0].ready(), f"central's pods: {[raw(p)['status'] for p in pods]}"

    await until("central is back", back, 300, cp)
    print(f"[nixkube] central was back after {time.monotonic() - begun:.0f} s", flush=True)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    await _registered(central, builder, cp)
    print(f"[nixkube] the builder was back after {time.monotonic() - begun:.0f} s", flush=True)
    if (now := (await _builder(api)).name) != builder.name:
        wrong.append(f"the restart of central replaced the builder {builder.name} with {now}")
    await central.exec([*NIX, "nix-store", "--realise", settings["busybox"]], container="pynixd")
    wrong += _expect("after the restart of central", await _report(central, settings, ["node-cp"]), PLAIN)
    stayed = set(was) & set(await _build_directories(builder))
    if stayed or not was:
        wrong.append(f"the build directories were {was} before the restart of central, and {stayed} are there after it")
    return wrong


async def _full_disk(vm: Machine, *, full: bool) -> None:
    """Put a build directory of 4 MiB over that of the builder on *vm*, or take it away."""
    # Not the container's first process: pynixd builds in a mount namespace of its own.
    zygotes = [p["pid"] for p in await vm.proc.find() if "pynixd_store.builder.zygote" in p["cmdline"]]
    pynixd, *_ = [pid for pid in zygotes if await _builds(vm, pid)]
    # The container has the host's /nix, so a store path runs in its mount namespace.
    tool = await vm.files.resolve(f"/run/current-system/sw/bin/{'mount' if full else 'umount'}")
    arguments = "-t tmpfs -o size=4m,mode=755 tmpfs /build/nix" if full else "/build/nix"
    await vm.succeed(f"nsenter -t {pynixd} -m {tool} {arguments}")


async def _check_full_disks(vms: Machines, central: Pod, settings: Settings, worker: Node) -> list[str]:
    """A build that each open builder failed for its full disk ends with their error. nixidae/nixidae#2343."""
    wrong: list[str] = []
    script = "head -c 20000000 /dev/zero > big && echo > $out"

    async def fails(what: str) -> None:
        begun = time.monotonic()
        with anyio.move_on_after(FAILS_SECONDS):
            code, said = await _build(central, _expression(settings, script))
            print(f"[nixkube] {what}: the client heard of it after {time.monotonic() - begun:.0f} s", flush=True)
            if code == 0 or "lack of free disk space" not in said:
                wrong.append(f"{what}: the build ended with {code}: {said[-1000:]}")
            return
        wrong.append(f"{what}: the client still waits after {FAILS_SECONDS} s")

    await _full_disk(vms.cp, full=True)
    await worker.cordon()
    try:
        await fails("one builder with a full disk, the other cordoned")
    finally:
        await worker.uncordon()
    await _full_disk(vms.worker, full=True)
    await fails("two builders with full disks")
    for vm in (vms.cp, vms.worker):
        await _full_disk(vm, full=False)
    return wrong


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    await wait_rolled_out(await DaemonSet.get(NAME, namespace=NAMESPACE, api=api), cp)
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    await central.exec([*NIX, "nix-store", "--realise", settings["busybox"]], container="pynixd")
    own = await _own_swap_settings(cp)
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
        await _check_schema(api, cp, central)
        wrong += await _check_behind(api, cp, central, settings)
        wrong += await _check_collections(api, cp, central, settings)
        wrong += await _check_swap_settings(api, cp, central, settings, own)
    finally:
        await worker.uncordon()
    await _check_ids(api, vms)
    await _registered(central, await _builder(api, "worker"), cp)
    wrong += await _check_reserved(api, cp, central, settings)
    wrong += await _check_full_disks(vms, central, settings, worker)
    wrong += await _check_central_restart(api, cp, central, settings)
    if wrong:
        raise MachineError("[cp] " + "\n".join(wrong))
