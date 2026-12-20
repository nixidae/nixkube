"""pynixd's build-pod mode on a live node. nixidae/nixidae#1560.

The manifest turns the mode on. This asks what that has to mean, and what
turning it off means:

  - the PriorityClass is there, below every ordinary pod
  - each node holds the seccomp profile under the kubelet's directory, the
    content pynixd ships
  - a pod that names the profile starts: the runtime loads it from nixkube's
    subdirectory
  - with the mode off, the node DaemonSet rolls and each node removes the
    directory, and the same pod no longer starts (the negative control)
  - with the mode on again, the profile is back
  - a CSI volume that asks for a farm (`presentation: farm`) arrives as one
    read-only bind per closure path, which the build pods take their inputs
    from; the same volume without the attribute has no binds (the negative
    control); a `hostUsers: false` pod's farm is reported, not asserted, as
    the runtime's idmap of each bind is unmeasured; the node keeps no farm
    mount after the pods go
  - a writable farm (`storeVolume`) puts the pod's output on its emptyDir:
    kubelet counts the output there and no input, and the emptyDir's path
    holds no mount
  - central builds a derivation that asks for it in a pynixd build pod, as
    uid 1000: the pod's `/nix` is a writable farm of one path central made for
    the build, its pynixd uses it as its own store, and it copies none of its
    input in (`../build-pod-store.nix`); the build pod names central's pod as
    its owner, from the downward API
  - where the NRI plugin labels the node `nixkube/nri-store`, that build goes to the NRI store template: the
    plugin binds its farm out of the node's mount table, so PID 1 gains no mount per store path; with the label
    `false`, the CSI template, whose binds PID 1 sees (the control). nixidae/nixidae#1832
  - with every node labelled as one that cannot sandbox in a pod, and
    `nixkube/build-runner` as the NRI plugin set it, central's build goes to
    the runner's template: its runner container is the builder, in Nix's
    sandbox as the NRI plugin makes it, with the store Nix's sandbox has

Through kr8s, from the host, at `<out>/access/kubeconfig`, which the cluster
phase's `bring_up` writes.
"""

import base64
import hashlib
import json
import re
import secrets
from typing import Any

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import DaemonSet, Node, Pod
from nixkube_uml import NAMESPACE, NODE_CONTAINER, PriorityClass, Settings, cluster, logs as pod_logs, raw
from vivarium_k8s import until
from vivarium_runner import Machine, MachineError, Machines

SECCOMP_DIR = "/var/lib/kubelet/seccomp"
ROLL_TIMEOUT = 5 * 60
POD_TIMEOUT = 5 * 60
# The reasons a container that never starts waits with.
NOT_STARTED = frozenset({"CreateContainerError", "CreateContainerConfigError", "RunContainerError", "StartError"})


async def _profile_pod(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> tuple[Pod, str]:
    """The probe's CSI container alone, running hello under the build pods' profile, until it ends."""
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    spec = job["spec"]["template"]["spec"]
    spec["restartPolicy"] = "Never"
    spec["containers"] = [c for c in spec["containers"] if c["name"] == "csi"]
    spec["containers"][0]["securityContext"] = {
        "seccompProfile": {"type": "Localhost", "localhostProfile": settings["buildPodSeccompProfile"]}
    }
    pod = Pod(
        {"metadata": {"generateName": "buildpods-seccomp-", "namespace": NAMESPACE}, "spec": spec},
        api=api,
    )
    await pod.create()

    async def ended() -> tuple[bool, str]:
        await pod.refresh()
        statuses = raw(pod).get("status", {}).get("containerStatuses", [])
        states = [s.get("state", {}) for s in statuses]
        done = bool(states) and all(
            "terminated" in state or state.get("waiting", {}).get("reason") in NOT_STARTED for state in states
        )
        return done, json.dumps(states)

    await until(f"pod {pod.name}", ended, POD_TIMEOUT, cp)
    said = await pod_logs(pod, "csi") if _ran(pod) else ""
    await pod.delete()
    return pod, said


FARM_MOUNT = "/mnt/csi"
# The tmpfs farm's store, `<volume>/nix/store`, and the writable farm's store disk, `<volume>/nix`.
FARM_POINT = re.compile(r"/nix-csi/volumes/[^/]+/nix(/store)?$")
WROTE = "nixkube-farm-wrote"
OUTPUT_BYTES = 4 << 20
STATS_TIMEOUT = 3 * 60


async def _check_store_disk(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> None:
    """A writable farm (`storeVolume`): kubelet counts the pod's output on its emptyDir, and no input.

    kubelet's walk crosses no other st_dev, and an input bind keeps the node store's, so an input bind at the
    emptyDir's own path would count. Its volume stats refresh once a minute (`--volume-stats-agg-period`)."""
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    spec = job["spec"]["template"]["spec"]
    spec["restartPolicy"] = "Never"
    spec["nodeSelector"] = {"kubernetes.io/hostname": cp.name}
    (container,) = (c for c in spec["containers"] if c["name"] == "csi")
    spec["containers"] = [container]
    container["securityContext"] = {"runAsUser": 1000, "runAsGroup": 1000}
    (volume,) = spec["volumes"]
    volume["csi"]["readOnly"] = False
    volume["csi"]["volumeAttributes"] |= {"presentation": "farm", "storeVolume": "disk"}
    spec["volumes"].append({"name": "disk", "emptyDir": {}})
    container["volumeMounts"].append({"name": "disk", "mountPath": "/disk", "readOnly": True})
    hello = settings["workloadStorePath"].removeprefix("/nix/store/")
    bin_ = f"{settings['busybox']}/bin"
    container["command"] = [
        f"{bin_}/sh",
        "-c",
        f"{FARM_MOUNT}/store/{hello}/bin/hello;"
        f" {bin_}/dd if=/dev/zero of={FARM_MOUNT}/store/output bs=1M count={OUTPUT_BYTES >> 20} && echo {WROTE};"
        f" {bin_}/touch {FARM_MOUNT}/store/{hello}/w 2>/dev/null && echo {WROTE}-bind; exec {bin_}/sleep 600",
    ]
    pod = Pod({"metadata": {"generateName": "buildpods-disk-", "namespace": NAMESPACE}, "spec": spec}, api=api)
    await pod.create()

    async def wrote() -> tuple[bool, str]:
        await pod.refresh()
        said = await pod_logs(pod, "csi") if raw(pod).get("status", {}).get("phase") == "Running" else ""
        return WROTE in said, said or json.dumps(raw(pod).get("status", {}))

    said = await until(f"pod {pod.name} writes its output", wrote, POD_TIMEOUT, cp)
    if "Hello, world!" not in said or f"{WROTE}-bind" in said:
        raise MachineError(f"[cp] a writable farm did not run hello, or an input took a write:\n{said}")

    async def counted() -> tuple[bool, int]:
        async with api.call_api("GET", url=f"nodes/{cp.name}/proxy/stats/summary") as response:
            # kubelet's stats summary, `pkg/kubelet/apis/stats/v1alpha1`: only the fields read here.
            pods: list[dict[str, Any]] = response.json().get("pods", [])
        volumes: list[dict[str, Any]] = next((p.get("volume", []) for p in pods if p["podRef"]["name"] == pod.name), [])
        used: int = next((v.get("usedBytes", 0) for v in volumes if v["name"] == "disk"), 0)
        return used >= OUTPUT_BYTES, used

    used = await until("kubelet counts the output on the emptyDir", counted, STATS_TIMEOUT, cp)
    uid = raw(pod)["metadata"]["uid"]
    disk = f"/var/lib/kubelet/pods/{uid}/volumes/kubernetes.io~empty-dir/disk"
    leaked = int((await cp.succeed(f"grep -c ' {disk}/' /proc/self/mountinfo || true")).stdout.strip() or 0)
    roots = f"{settings['workloadStorePath']} {settings['busybox']}"
    closure = int((await cp.succeed(f"du -scb $(nix-store --query --requisites {roots}) | tail -1")).stdout.split()[0])
    await pod.delete()
    # Nix's database holds an 8 MiB `reserved` file (measured, tests/nixos/csi-farm-disk.nix).
    if leaked or used >= OUTPUT_BYTES + (16 << 20):
        raise MachineError(f"[cp] the emptyDir counts {used} bytes and holds {leaked} mounts; the closure is {closure}")
    print(
        f"[nixkube] kubelet counts {used} bytes on a writable farm's emptyDir for a {OUTPUT_BYTES}-byte output;"
        f" the closure is {closure} bytes, and the emptyDir's path holds no mount",
        flush=True,
    )


async def _farm_pod(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, *, farm: bool, host_users: bool) -> str:
    """The probe's CSI container alone, on `cp`, saying what its volume holds: its log, or why it never ran."""
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    spec = job["spec"]["template"]["spec"]
    spec["restartPolicy"] = "Never"
    spec["nodeSelector"] = {"kubernetes.io/hostname": cp.name}
    if not host_users:
        spec["hostUsers"] = False
    (container,) = (c for c in spec["containers"] if c["name"] == "csi")
    spec["containers"] = [container]
    if farm:
        (volume,) = spec["volumes"]
        volume["csi"]["volumeAttributes"]["presentation"] = "farm"
    store = f"{FARM_MOUNT}/store" if farm else f"{FARM_MOUNT}/nix/store"
    hello = settings["workloadStorePath"].removeprefix("/nix/store/")
    bin_ = f"{settings['busybox']}/bin"
    container["command"] = [
        f"{bin_}/sh",
        "-c",
        f"{store}/{hello}/bin/hello; echo binds=$({bin_}/grep -c ' {store}/' /proc/self/mountinfo);"
        f" {bin_}/touch {store}/w 2>/dev/null && echo {WROTE}-store;"
        f" {bin_}/touch {store}/{hello}/w 2>/dev/null && echo {WROTE}-bind;"
        f" {bin_}/touch {FARM_MOUNT}/w 2>/dev/null && echo top-writable; true",
    ]
    pod = Pod({"metadata": {"generateName": "buildpods-farm-", "namespace": NAMESPACE}, "spec": spec}, api=api)
    await pod.create()

    async def ended() -> tuple[bool, str]:
        await pod.refresh()
        states = [s.get("state", {}) for s in raw(pod).get("status", {}).get("containerStatuses", [])]
        waiting = [s.get("waiting", {}).get("reason") for s in states]
        done = bool(states) and all("terminated" in s or w in NOT_STARTED for s, w in zip(states, waiting, strict=True))
        return done, json.dumps(raw(pod).get("status", {}))

    await until(f"pod {pod.name}", ended, POD_TIMEOUT, cp)
    said = await pod_logs(pod, "csi") if _ran(pod) else f"never ran: {_waiting(pod)}"
    await pod.delete()
    return said


# Run by nix-node's own Python: a publish that died after the store disk's bind and before its `MS_PRIVATE`
# left the bind in kubelet's peer group, and the next publish takes the bind as it finds it.
RETRIED_PUBLISH = """
import os, sys
from pathlib import Path
from src.volume import bind_store_disk, mount_farm
root = Path(sys.argv[1])
disk, volume, source = root / "pods/u/volumes/kubernetes.io~empty-dir/store", root / "volume", root / "src/fake"
for path in (disk, volume / "nix/var", source):
    path.mkdir(parents=True, exist_ok=True)
(source / "lib.so").write_text("payload")
if os.system(f"mount --bind {disk} {volume / 'nix'}") != 0:
    raise SystemExit("the dead publish's bind failed")
bind_store_disk(volume, disk)
mount_farm(volume, [source], writable=True)
"""


async def _check_retried_publish(cp: Machine) -> None:
    """A retried `storeVolume` publish keeps the farm off the emptyDir's path, so kubelet's teardown of the
    emptyDir cannot delete through a bind into the node's store. nixidae/nixidae#1834: one did, on a node where
    an OOM killed nix-node mid-publish, and the node's openssl lost its files."""
    root = "/var/lib/kubelet/nixkube-retried-publish"
    disk = f"{root}/pods/u/volumes/kubernetes.io~empty-dir/store"
    await cp.succeed(f'mkdir -p {root} && printf %s "$SCRIPT" > {root}/publish.py', env={"SCRIPT": RETRIED_PUBLISH})
    # The node container's Python: the interpreter of the `nixkube` script its wrapper execs.
    container = "$(crictl ps --name nix-node -q | head -1)"
    wrapper = (await cp.succeed(f"crictl exec {container} cat /nix/var/result/bin/nixkube")).stdout
    script = wrapper.strip().splitlines()[-1].split('"')[1]
    python = (await cp.succeed(f"crictl exec {container} head -1 {script}")).stdout.strip().removeprefix("#!")
    await cp.succeed(f"crictl exec {container} {python} {root}/publish.py {root}")
    reached = (await cp.execute(f"cat {disk}/store/fake/lib.so")).returncode == 0
    await cp.execute(f"rm -rf {disk}")
    kept = (await cp.execute(f"cat {root}/src/fake/lib.so")).stdout.strip()
    await cp.execute(f"crictl exec {container} umount -l {root}/volume/nix; rm -rf {root}")
    if reached or kept != "payload":
        raise MachineError(f"[cp] a retried publish's farm reached the emptyDir: {reached}; the source kept {kept!r}")
    print("[nixkube] a retried storeVolume publish keeps its farm off the emptyDir's path", flush=True)


# Run by nix-node's own Python: a container of the pod plants links in its emptyDir while the plugin prepares the
# pod store, and one in place of `store` before a later container's mount worker places its stubs there.
RACED_POD_STORE = """
import os, subprocess, sys
from pathlib import Path
import anyio
import src.nri.pod_store as ps
from src.nri.farm import build_farm, detach_namespace
def main():
    # The whole closure, as a pod gets: `--load-db` refuses a path whose references are not valid.
    requisites = subprocess.run(["nix-store", "--query", "--requisites", sys.argv[2]], check=True, capture_output=True, text=True)
    root, closure = Path(sys.argv[1]), [Path(line) for line in requisites.stdout.split()]
    disk, later, outside = root / "disk", root / "later", root / "outside"
    for path in (disk, later, outside):
        path.mkdir(parents=True)
    os.chmod(disk, 0o777)
    real = ps.init_database
    async def raced(state_dir, paths):
        for name in ("var", "store"):
            os.symlink(outside, disk / name)
        await real(state_dir, paths)
        print("database-written", flush=True)
    ps.init_database = raced
    try:
        anyio.run(ps.prepare_pod_store, ps.PodStore(disk=disk, uid=1000, gid=1000), closure)
    except Exception as error:
        print("prepare refused:", error)
    os.symlink(outside, later / "store")
    pid = os.fork()
    if pid == 0:
        try:
            detach_namespace()
            build_farm(later / "store", closure)
        except Exception as error:
            print("worker refused:", error)
        os._exit(0)
    os.waitpid(pid, 0)
# The pod store's writer is spawned, and a spawned process imports this file again.
if __name__ == "__main__":
    main()
"""


async def _check_pod_store_race(cp: Machine, settings: Settings) -> None:
    """The NRI pod store's root writes stay in the pod's emptyDir, whatever links the pod plants there while
    they run. nixidae/nixidae#1835."""
    root = "/var/lib/kubelet/nixkube-pod-store-race"
    await cp.succeed(
        f'rm -rf {root} && mkdir -p {root} && printf %s "$SCRIPT" > {root}.py', env={"SCRIPT": RACED_POD_STORE}
    )
    container = "$(crictl ps --name nix-node -q | head -1)"
    wrapper = (await cp.succeed(f"crictl exec {container} cat /nix/var/result/bin/nixkube")).stdout
    script = wrapper.strip().splitlines()[-1].split('"')[1]
    python = (await cp.succeed(f"crictl exec {container} head -1 {script}")).stdout.strip().removeprefix("#!")
    # With the environment the wrapper exports: the database is `nix-store --load-db`, found on its PATH.
    exports = "\n".join(line for line in wrapper.splitlines() if line.startswith("export "))
    run = f"{exports}\nexec {python} {root}.py {root} {settings['busybox']}\n"
    await cp.succeed(f'printf %s "$RUN" > {root}.sh', env={"RUN": run})
    said = (await cp.succeed(f"crictl exec {container} sh {root}.sh")).stdout
    leaked = (await cp.succeed(f"find {root}/outside -mindepth 1 | head -5")).stdout.strip()
    await cp.execute(f"rm -rf {root} {root}.py {root}.sh")
    if leaked:
        raise MachineError(f"[cp] the pod store's root writes left the emptyDir through a link: {leaked}\n{said}")
    # Else the check proves nothing: the writer, which the links race, never ran.
    if "database-written" not in said:
        raise MachineError(f"[cp] the raced pod store stopped before its writer ran:\n{said}")
    print(f"[nixkube] the pod store writes nothing through a planted link: {' '.join(said.split())[:300]}", flush=True)


async def _check_farm(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> None:
    # The volume holds every store path the pod names: hello, and the busybox its command runs.
    roots = f"{settings['workloadStorePath']} {settings['busybox']}"
    closure = len(set((await cp.succeed(f"nix-store --query --requisites {roots}")).stdout.split()))
    said = await _farm_pod(api, cp, settings, farm=True, host_users=True)
    if "Hello, world!" not in said or f"binds={closure}" not in said or WROTE in said:
        raise MachineError(f"[cp] a farm volume is not {closure} read-only binds:\n{said}")
    print(f"[nixkube] a farm volume holds {closure} read-only binds, and runs hello", flush=True)
    # mount(2) ignores MS_RDONLY when it makes a bind, so the publish's top mount reaches kubelet writable, for every
    # bind volume; a volumeMount with readOnly closes it. Reported, as it is not the farm's.
    print(f"[nixkube] the farm target's top is writable without readOnly on the mount: {'top-writable' in said}")

    said = await _farm_pod(api, cp, settings, farm=False, host_users=True)
    if "Hello, world!" not in said or "binds=0" not in said:
        raise MachineError(f"[cp] the same volume without the attribute is not bind-free:\n{said}")
    print("[nixkube] without presentation: farm the volume has no binds (the control)", flush=True)

    said = await _farm_pod(api, cp, settings, farm=True, host_users=False)
    print(f"[nixkube] a hostUsers: false pod's farm: {' '.join(said.split())[:300]}", flush=True)

    await _check_store_disk(api, cp, settings)
    await _check_retried_publish(cp)
    await _check_pod_store_race(cp, settings)

    async def detached() -> tuple[bool, str]:
        # The mount point, field 5: a composefs overlay names `<volume>/erofs::/nix/store` in its options.
        table = (await cp.succeed(f"crictl exec {NODE_CONTAINER} cat /proc/self/mountinfo")).stdout
        left = [line.split()[4] for line in table.splitlines() if FARM_POINT.search(line.split()[4])]
        return not left, f"farm mounts in the node container: {left[:5]}"

    await until("the node detaches every farm", detached, POD_TIMEOUT, cp)
    print("[nixkube] the node keeps no farm mount after the pods go", flush=True)


BUILT = "output says: built-from-the-farm"
CENTRAL_NIX = ["env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock"]
FARM_FEATURE = "nixkube-podfarm"
BUILD_PODS = "pynixd.nixidae.org/build=true"
FARM_ROOT = re.compile(r"/nix/store/[0-9a-z]{32}-pynixd-build-inputs")


def _field(log: str, event: str, name: str) -> int:
    """The integer *name* on the last line of *event*, in either of structlog's renderings."""
    line = next((line for line in reversed(log.splitlines()) if event in line), None)
    found = re.search(rf"\b{name}\W+(\d+)", line or "")
    if found is None:
        raise MachineError(f"[cp] no {event} line with {name} in:\n{log}")
    return int(found.group(1))


async def _central(central: Pod, *command: str) -> str:
    done = await central.exec([*CENTRAL_NIX, *command], container="pynixd", check=False)
    out, err = done.stdout.decode(), done.stderr.decode()
    if done.returncode != 0:
        raise MachineError(f"[cp] {' '.join(command)} in pynixd-0 exited {done.returncode}:\n{out}\n{err}")
    return out + err


async def _owners(api: kr8s.asyncio.Api, owners: dict[str, list[str]]) -> None:
    """The UIDs each build pod names as its owners: the downward API gives central its own."""
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        owners[pod.name] = [ref["uid"] for ref in raw(pod)["metadata"].get("ownerReferences", [])]


STORE_VOLUME_ANNOTATION = "nixkube.nixidae.org/store-volume"
NRI_STORE = "nixkube/nri-store"
POD_MOUNT = " /var/lib/kubelet/pods/"
MOUNT_SAMPLE_SECONDS = 0.2


async def _pod_mounts(node: Machine) -> int:
    """The mounts under the kubelet's pods directory that the node's PID 1 sees: what systemd makes a unit of."""
    return int((await node.succeed(f"grep -c '{POD_MOUNT}' /proc/1/mountinfo || true")).stdout.strip() or 0)


async def _sample_pod_mounts(nodes: list[Machine], peak: dict[str, int]) -> None:
    """The most of `_pod_mounts` on each node until cancelled. Sampled: a mount table change has no event to wait
    on from outside the guest, and a build pod lives seconds."""
    while True:
        for node in nodes:
            peak[node.name] = max(peak.get(node.name, 0), await _pod_mounts(node))
        await anyio.sleep(MOUNT_SAMPLE_SECONDS)


async def _build_pods(api: kr8s.asyncio.Api, pods: dict[str, dict[str, Any]]) -> None:
    """Each build pod as the API last showed it; Any: a pod manifest."""
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        pods[pod.name] = raw(pod)


def _route(pod: dict[str, Any]) -> str:  # Any: a pod manifest
    """How the pod gets its `/nix`: `nri` from the plugin on the store emptyDir, `csi` from a CSI volume."""
    csi = any("csi" in volume for volume in pod["spec"].get("volumes", []))
    nri = STORE_VOLUME_ANNOTATION in pod["metadata"].get("annotations", {})
    return "csi+nri" if csi and nri else "csi" if csi else "nri" if nri else "none"


async def _central_farm_build(
    api: kr8s.asyncio.Api, settings: Settings, nodes: list[Machine], name: str, route: str
) -> tuple[int, int]:
    """Central builds *name* in a pod whose `/nix` is a farm of one path central made for the build
    (`../build-pod-store.nix`), by *route* (`_route`). Answers the most mounts under the kubelet's pods directory
    that PID 1 of a node gained during the build, and the farm's closure size.

    The build's input is busybox. The pod copies no byte of it from central, and its store holds exactly the
    closure of the path central made.

    The build chmods a directory it made, as stdenv's unpack does. The pod's `fsGroup` volume is setgid, and Nix's
    seccomp filter refuses a chmod that keeps S_ISGID: every stdenv build failed there (nixidae/nixidae#1642).
    """
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    busybox = settings["busybox"]
    await _central(central, "nix-store", "--realise", busybox)
    # A name of this run's own: a rerun at a pause would find the output in central's store and start no pod.
    name = f"{name}-{secrets.token_hex(3)}"
    expr = (
        f'derivation {{ name = "{name}"; system = builtins.currentSystem;'
        f' builder = "${{builtins.storePath "{busybox}"}}/bin/sh";'
        f' args = [ "-c" "{busybox}/bin/mkdir d && {busybox}/bin/chmod u+w d && {busybox}/bin/echo {BUILT} > $out" ];'
        f' requiredSystemFeatures = [ "{FARM_FEATURE}" ]; }}'
    )
    earlier = {
        pod.name
        async for pod in api.get("pods", namespace=NAMESPACE, label_selector=BUILD_PODS)
        if isinstance(pod, Pod)
    }
    before = {node.name: await _pod_mounts(node) for node in nodes}
    peak = dict(before)
    owners: dict[str, list[str]] = {}
    pods: dict[str, dict[str, Any]] = {}
    async with anyio.create_task_group() as watching:
        watching.start_soon(_owners, api, owners)
        watching.start_soon(_build_pods, api, pods)
        watching.start_soon(_sample_pod_mounts, nodes, peak)
        said = await _central(central, "nix-build", "--no-out-link", "--expr", expr)
        watching.cancel_scope.cancel()
    print(f"[nixkube] central's {route} farm build pod said:\n{said}", flush=True)
    uid = str(raw(central)["metadata"]["uid"])
    if not owners or any(found != [uid] for found in owners.values()):
        raise MachineError(f"[cp] the build pods name the owners {owners}, not pynixd-0's UID {uid}")
    print(f"[nixkube] pynixd-0 owns each build pod: {sorted(owners)}", flush=True)
    # The watch lists the pods an earlier build left too.
    routes = {pod: _route(manifest) for pod, manifest in pods.items() if pod not in earlier}
    if not routes or set(routes.values()) != {route}:
        raise MachineError(f"[cp] the build pods took the routes {routes}, not {route}")
    central_log = await pod_logs(central, "pynixd")
    # Central sends what the pod's store lacks (`prepare_build`): a farm holds every input.
    if (moved := _field(central_log, "build_pod_done", "inputs_bytes")) != 0:
        raise MachineError(f"[cp] central sent the farm build pod {moved} bytes of inputs:\n{said}")
    # One root for every build here: the same inputs make the same path (`farm_text`).
    roots = set(FARM_ROOT.findall(central_log))
    if len(roots) != 1:
        raise MachineError(f"[cp] central's log names {len(roots)} farm roots, not one: {sorted(roots)}")
    (root,) = roots
    closure = len((await _central(central, "nix-store", "--query", "--requisites", root)).split())
    gained = max(peak[node] - before[node] for node in before)
    print(
        f"[nixkube] central's {route} build pod built in a farm of {root}: {closure} paths, 0 bytes copied;"
        f" PID 1 of a node gained at most {gained} pod mounts",
        flush=True,
    )
    return gained, closure


async def _check_central_farm_build(api: kr8s.asyncio.Api, settings: Settings, nodes: list[Machine]) -> None:
    """Central's build goes to the NRI store template where the plugin labels the node, else to the CSI one.

    The NRI route binds the farm in the plugin's own mount namespace and attaches it in the container's, so the
    node's PID 1 never sees a bind: nixidae/nixidae#1832, where systemd stalled on farm binds as mount units and
    the watchdog reset the node. The CSI route is the control: its farm is in the namespace kubelet sees.
    """
    labelled = {
        node.name: raw(node)["metadata"].get("labels", {}).get(NRI_STORE)
        async for node in api.get("nodes")
        if isinstance(node, Node)
    }
    if set(labelled.values()) != {"true"}:
        raise MachineError(f"[cp] the NRI plugin did not label every node {NRI_STORE}=true: {labelled}")
    gained, closure = await _central_farm_build(api, settings, nodes, "nixkube-central-farm-nri", "nri")
    # A pod's secret and projected volumes are mounts of their own: a few, never one per store path.
    if gained >= closure // 2:
        raise MachineError(f"[cp] PID 1 gained {gained} pod mounts for an NRI farm of {closure} paths")
    await _label_nodes(api, {NRI_STORE: "false"})
    try:
        gained, closure = await _central_farm_build(api, settings, nodes, "nixkube-central-farm", "csi")
    finally:
        await _label_nodes(api, {NRI_STORE: "true"})
    # Half, as the NRI bound: another pod's teardown in the window must not fail the control.
    if gained < closure // 2:
        raise MachineError(f"[cp] PID 1 gained only {gained} pod mounts for a CSI farm of {closure} paths")


SEEN_OUTPUT = "nixkube-seen-output"


async def _check_seen_store(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> None:
    """A build container's `/nix` holds its own closure and nothing of its controller's, and the controller sees
    that store at `/build/nix`: inputs readable, the build's output there (pynixd/docs/design/build-pod-isolation.md).

    The controller's closure adds hello to the build's busybox, so a shared store would show hello in the build."""
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    (template,) = (c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == "csi")
    busybox, hello = settings["busybox"], settings["workloadStorePath"]
    bin_ = f"{busybox}/bin"

    def container(name: str, script: str, mounts: list[dict[str, str | bool]]) -> dict[str, Any]:  # Any: a container
        return {
            "name": name,
            "image": template["image"],
            "command": [f"{bin_}/sh", "-c", script],
            "securityContext": {"runAsUser": 1000, "runAsGroup": 1000},
            "volumeMounts": mounts,
        }

    build = (
        f"echo build-store=$({bin_}/ls /nix/store | {bin_}/tr '\\n' ' ');"
        f" echo out > /nix/store/{SEEN_OUTPUT}; exec {bin_}/sleep 600"
    )
    ctl = (
        f"for i in $({bin_}/seq 120); do [ -e /build/nix/store/{SEEN_OUTPUT} ] && break; {bin_}/sleep 0.5; done;"
        f" echo ctl-sees=$({bin_}/ls /build/nix/store | {bin_}/tr '\\n' ' ');"
        f" /build/nix/store/{busybox.removeprefix('/nix/store/')}/bin/busybox true && echo inputs-readable;"
        f" [ -x {hello}/bin/hello ] && echo own-store-kept;"
        f" echo done; exec {bin_}/sleep 600"
    )
    pod = Pod(
        {
            "metadata": {
                "generateName": "buildpods-seen-",
                "namespace": NAMESPACE,
                "annotations": {
                    "nixkube.nixidae.org/store-volume.ctl": "ctlstore",
                    "nixkube.nixidae.org/store.ctl": f"{busybox} {hello}",
                    "nixkube.nixidae.org/store-volume.build": "buildstore",
                    "nixkube.nixidae.org/store.build": busybox,
                    "nixkube.nixidae.org/sees.ctl": "build:/build/nix",
                },
            },
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {"kubernetes.io/hostname": cp.name},
                # kubelet makes an emptyDir only for a volume some container mounts.
                "containers": [
                    container(
                        "ctl",
                        ctl,
                        [
                            {"name": "work", "mountPath": "/build"},
                            {"name": "ctlstore", "mountPath": "/store-disk", "readOnly": True},
                        ],
                    ),
                    container("build", build, [{"name": "buildstore", "mountPath": "/store-disk", "readOnly": True}]),
                ],
                "volumes": [{"name": n, "emptyDir": {}} for n in ("ctlstore", "buildstore", "work")],
            },
        },
        api=api,
    )
    await pod.create()

    async def said() -> tuple[bool, str]:
        await pod.refresh()
        status = raw(pod).get("status", {})
        states = [s.get("state", {}) for s in status.get("containerStatuses", [])]
        reasons = {s.get("waiting", {}).get("reason") for s in states}
        if reasons & NOT_STARTED or any("terminated" in s for s in states):
            return True, f"never ran: {json.dumps(status)}"
        if status.get("phase") != "Running":
            return False, json.dumps(status)
        text = await pod_logs(pod, "ctl")
        return "done" in text, text

    ctl_said = await until(f"pod {pod.name} reports its stores", said, POD_TIMEOUT, cp)
    build_said = await pod_logs(pod, "build") if not ctl_said.startswith("never ran") else ""
    await pod.delete()
    closure = (await cp.succeed(f"nix-store --query --requisites {busybox}")).stdout.split()
    names = {path.removeprefix("/nix/store/") for path in closure}

    def listed(text: str, key: str) -> set[str]:
        line = next((line for line in text.splitlines() if line.startswith(f"{key}=")), "")
        return set(line.removeprefix(f"{key}=").split())

    in_build, seen = listed(build_said, "build-store"), listed(ctl_said, "ctl-sees")
    if in_build != names or seen != names | {SEEN_OUTPUT} or "inputs-readable" not in ctl_said:
        raise MachineError(
            "[cp] the build container's store is not its own closure, or the controller does not see it:"
            f"\nbuild: {build_said}\nctl: {ctl_said}\nclosure: {sorted(names)}"
        )
    if "own-store-kept" not in ctl_said:
        raise MachineError(f"[cp] the controller lost its own store beside the seen one:\n{ctl_said}")
    print(
        f"[nixkube] a build container's store holds its {len(names)} closure paths and nothing of its controller's;"
        " the controller sees it at /build/nix with its output",
        flush=True,
    )


SANDBOX_OUTPUT = "nixkube-sandbox-output"
ETC_FILES = ("passwd", "group", "hosts", "nsswitch.conf")


async def _check_sandbox_store(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> None:
    """A build container on the NRI store route is Nix's sandbox: `/bin/launcher` runs its builder with the output
    on the controller's FIFO, in its own namespaces, under Nix's filter, with a store of its own closure alone
    (pynixd/docs/design/build-pod-isolation.md)."""
    job = json.loads(await anyio.Path(settings["probeRo"]).read_text())
    (template,) = (c for c in job["spec"]["template"]["spec"]["containers"] if c["name"] == "csi")
    busybox, hello = settings["busybox"], settings["workloadStorePath"]
    bin_ = f"{busybox}/bin"
    run = "/build/run"
    prepare = (
        f"{bin_}/mkdir -p {run} /build/etc && {bin_}/mkfifo {run}/log"
        " && echo 'nixbld:x:1000:1000::/build:/noshell' > /build/etc/passwd"
        " && echo 'nixbld:!:1000:' > /build/etc/group"
        " && echo '127.0.0.1 localhost' > /build/etc/hosts && echo 'hosts: files' > /build/etc/nsswitch.conf"
    )
    # A postStart hook runs beside the container's command, not before it.
    ctl = (
        f"until [ -p {run}/log ]; do {bin_}/sleep 0.1; done;"
        f" {bin_}/cat {run}/log > {run}/got & {bin_}/touch {run}/ready;"
        f" for i in $({bin_}/seq 240); do [ -e {run}/exit ] && break; {bin_}/sleep 0.5; done; wait;"
        f" echo exit=$({bin_}/cat {run}/exit); {bin_}/cat {run}/got;"
        f" [ -e /build/nix/store/{SANDBOX_OUTPUT} ] && echo ctl-sees-output; echo done; exec {bin_}/sleep 600"
    )
    builder = (
        "echo host=$(hostname); echo net=$(ls /sys/class/net | tr '\\n' ' ');"
        " echo store=$(ls /nix/store | tr '\\n' ' ');"
        " echo seccomp=$(grep '^Seccomp:' /proc/self/status | tr -d '\\t' | cut -d: -f2);"
        " [ -e /var/run/secrets/kubernetes.io ] && echo token-present;"
        " echo kube-env=${KUBERNETES_SERVICE_HOST:-none};"
        f" echo out > /nix/store/{SANDBOX_OUTPUT}"
    )
    user = {"runAsUser": 1000, "runAsGroup": 1000}
    pod = Pod(
        {
            "metadata": {
                "generateName": "buildpods-sandbox-",
                "namespace": NAMESPACE,
                "annotations": {
                    "nixkube.nixidae.org/store-volume.ctl": "ctlstore",
                    # hello is the controller's alone: the builder's store listing must not show it.
                    "nixkube.nixidae.org/store.ctl": f"{busybox} {hello}",
                    "nixkube.nixidae.org/store-volume.build": "buildstore",
                    "nixkube.nixidae.org/store.build": busybox,
                    "nixkube.nixidae.org/sees.ctl": "build:/build/nix",
                    "nixkube.nixidae.org/build-sandbox": "build",
                    "nixkube.nixidae.org/build-shell": f"{bin_}/sh",
                    "nixkube.nixidae.org/build-launcher": settings["launcher"],
                },
            },
            "spec": {
                "restartPolicy": "Never",
                "nodeSelector": {"kubernetes.io/hostname": cp.name},
                "containers": [
                    {
                        "name": "ctl",
                        "image": template["image"],
                        "command": [f"{bin_}/sh", "-c", ctl],
                        "securityContext": user,
                        # The builder's files exist before the kubelet creates it: it waits on this hook.
                        "lifecycle": {"postStart": {"exec": {"command": [f"{bin_}/sh", "-c", prepare]}}},
                        "volumeMounts": [
                            {"name": "work", "mountPath": "/build"},
                            {"name": "ctlstore", "mountPath": "/store-disk", "readOnly": True},
                        ],
                    },
                    {
                        "name": "build",
                        "image": template["image"],
                        "command": ["/bin/launcher", run, "--", "/bin/sh", "-c", builder],
                        "env": [{"name": "PATH", "value": bin_}],
                        "securityContext": user,
                        "volumeMounts": [
                            {"name": "work", "mountPath": "/build"},
                            {"name": "buildstore", "mountPath": "/store-disk", "readOnly": True},
                            *(
                                {"name": "work", "mountPath": f"/etc/{name}", "subPath": f"etc/{name}"}
                                for name in ETC_FILES
                            ),
                        ],
                    },
                ],
                "volumes": [{"name": n, "emptyDir": {}} for n in ("ctlstore", "buildstore", "work")],
            },
        },
        api=api,
    )
    await pod.create()

    async def said() -> tuple[bool, str]:
        await pod.refresh()
        status = raw(pod).get("status", {})
        states = [s.get("state", {}) for s in status.get("containerStatuses", [])]
        reasons = {s.get("waiting", {}).get("reason") for s in states}
        if reasons & NOT_STARTED or any("terminated" in s and s["terminated"].get("exitCode") for s in states):
            return True, f"never ran: {json.dumps(status)}"
        if status.get("phase") != "Running":
            return False, json.dumps(status)
        text = await pod_logs(pod, "ctl")
        return "done" in text, text

    text = await until(f"pod {pod.name} runs its sandboxed build", said, POD_TIMEOUT, cp)
    await pod.delete()
    closure = (await cp.succeed(f"nix-store --query --requisites {busybox}")).stdout.split()
    names = {path.removeprefix("/nix/store/") for path in closure}

    def field(key: str) -> str:
        return next((line.removeprefix(f"{key}=") for line in text.splitlines() if line.startswith(f"{key}=")), "")

    wrong = {
        name: value
        for name, value, want in (
            ("exit", field("exit"), "0"),
            ("host", field("host"), "localhost"),
            ("net", field("net").strip(), "lo"),
            ("seccomp", field("seccomp").strip(), "2"),
            ("kube-env", field("kube-env"), "none"),
            ("store", " ".join(sorted(field("store").split())), " ".join(sorted(names))),
        )
        if value != want
    }
    if wrong or "token-present" in text or "ctl-sees-output" not in text:
        raise MachineError(f"[cp] the build container on the NRI store route is not Nix's sandbox: {wrong}\n{text}")
    print(
        f"[nixkube] /bin/launcher ran a build on the NRI store route as Nix's sandbox: host localhost, net lo,"
        f" Nix's filter, no token, {len(names)} store paths of its own; its log came over the FIFO",
        flush=True,
    )


USERNS = "nixkube/userns"
BUILD_RUNNER = "nixkube/build-runner"
RUNNER_TIMEOUT = 3 * 60


async def _label_nodes(api: kr8s.asyncio.Api, labels: dict[str, str]) -> None:
    async for node in api.get("nodes"):
        if not isinstance(node, Node):
            raise MachineError(f"[cp] kr8s listed a node as {type(node).__name__}")
        await node.patch({"metadata": {"labels": labels}})


async def _label_userns(api: kr8s.asyncio.Api, value: str) -> None:
    await _label_nodes(api, {USERNS: value})


async def _check_runner_label(api: kr8s.asyncio.Api) -> None:
    """nixkube's NRI plugin labels its node for the runner's template: nothing in this test writes the label first."""
    found = {
        node.name: raw(node)["metadata"].get("labels", {}).get(BUILD_RUNNER)
        async for node in api.get("nodes")
        if isinstance(node, Node)
    }
    if set(found.values()) != {"true"}:
        raise MachineError(f"[cp] the NRI plugin did not label every node {BUILD_RUNNER}=true: {found}")
    print(f"[nixkube] the NRI plugin labelled every node {BUILD_RUNNER}=true", flush=True)


RUNNER_POD = "nixkube.nixidae.org/build-runner"
SANDBOX_ANNOTATION = "nixkube.nixidae.org/build-sandbox"
FARM_ANNOTATION = "nixkube.nixidae.org/build-farm"
# What a build in Nix's sandbox sees, as the runner's builder writes it to `$out`.
RUNNER_EXPECTED = {
    "host": "localhost",
    "id": "1000:100",
    "groups": "100",
    "netdev": "3",
    "sh": "yes",
    "job": "no",
    "token": "no",
    "nixbld": "1",
    "cores": "1",
    # Nix gives the builder a pseudo-terminal for stdout and stderr, and `/dev/null` as stdin (measured).
    "tty": "yes",
    "stdin": "other",
}


SHELL_ANNOTATION = "nixkube.nixidae.org/build-shell"


async def _runner_templates(api: kr8s.asyncio.Api, seen: dict[str, bool], shells: set[str], before: set[str]) -> None:
    """Whether each new build pod is a runner build pod, and the build shell it names; *before* are the pods an
    earlier build left."""
    async for _event, pod in api.watch("pods", namespace=NAMESPACE, label_selector=BUILD_PODS):
        if pod.name not in before:
            metadata = raw(pod)["metadata"]
            seen[pod.name] = metadata.get("labels", {}).get(RUNNER_POD) == "true"
            if shell := metadata.get("annotations", {}).get(SHELL_ANNOTATION):
                shells.add(shell)


def store_path_of(path: str) -> str:
    """The store path that *path* is in."""
    return "/".join(path.split("/")[:4])


async def _sandbox_store(central: Pod, busybox: str, shells: set[str]) -> set[str]:
    """What Nix's sandbox holds in `/nix/store` for the runner's build before its output: the closure of its input,
    and the closure of each store path in `sandbox-paths` (the shell). `chroot-derivation-builder.cc:52`,
    `derivation-building-goal.cc:951`."""
    roots = [busybox, *(store_path_of(shell) for shell in shells)]
    closure = (await _central(central, "nix-store", "--query", "--requisites", *roots)).split()
    return {path.removeprefix("/nix/store/") for path in closure}


FIXED_TEXT = "fixed\n"
"""A runner pod keeps the pod's network for a fixed-output build; a pod without one refuses it
(`build_pods.plain_pod_refusal`, nixidae/nixidae#1694, #1967). The build here needs no network: it proves the
runner takes and builds the shape."""


def _fixed(busybox: str) -> str:
    digest = base64.b64encode(hashlib.sha256(FIXED_TEXT.encode()).digest()).decode()
    return (
        f'derivation {{ name = "nixkube-runner-fixed"; system = builtins.currentSystem;'
        f' builder = "${{builtins.storePath "{busybox}"}}/bin/sh"; args = [ "-c" "echo fixed > $out" ];'
        f' outputHashMode = "flat"; outputHashAlgo = "sha256"; outputHash = "sha256-{digest}";'
        f' requiredSystemFeatures = [ "{FARM_FEATURE}" ]; }}'
    )


async def _check_runner_build(api: kr8s.asyncio.Api, settings: Settings) -> None:
    """With every node labelled as one where a user namespace fails, central takes the runner's template.

    The runner container is the builder, and nixkube's NRI plugin makes it Nix's sandbox: the host name
    `localhost`, loopback alone, uid 1000 and gid 100, Nix's `/etc/passwd`, the build shell at `/bin/sh`, no
    job key and no service account token. What the builder writes to stdout and stderr reaches the client in
    the order it wrote it.
    """
    central = await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)
    busybox = settings["busybox"]
    b = f"{busybox}/bin"
    # The chmod is stdenv's unpack in miniature: a setgid build directory fails it (nixidae/nixidae#1642).
    script = (
        f"{b}/mkdir d && {b}/chmod u+w d || exit 1;"
        f" echo to-stdout; echo to-stderr >&2; echo again-stdout;"
        f" echo host=$({b}/hostname) id=$({b}/id -u):$({b}/id -g) groups=$({b}/id -G | {b}/tr ' ' ,)"
        f" netdev=$({b}/wc -l < /proc/net/dev) sh=$(test -x /bin/sh && echo yes || echo no)"
        f" job=$(test -e /run/pynixd-job && echo yes || echo no)"
        f" token=$(test -e /var/run/secrets/kubernetes.io && echo yes || echo no)"
        f" nixbld=$({b}/grep -c nixbld /etc/passwd) cores=$NIX_BUILD_CORES"
        f" tty=$(test -t 2 && echo yes || echo no) stdin=$(test -t 0 && echo tty || echo other)"
        f" store=$({b}/ls /nix/store | {b}/tr '\\\\n' ,) > $out"
    )

    def expr(name: str, feature: str) -> str:
        return (
            f'derivation {{ name = "{name}"; system = builtins.currentSystem;'
            f' builder = "${{builtins.storePath "{busybox}"}}/bin/sh"; args = [ "-c" "{script}" ];'
            f" requiredSystemFeatures = [ {feature} ]; }}"
        )

    seen: dict[str, bool] = {}
    shells: set[str] = set()
    before = {
        pod.name
        async for pod in api.get("pods", namespace=NAMESPACE, label_selector=BUILD_PODS)
        if isinstance(pod, Pod)
    }
    await _label_userns(api, "false")
    try:
        async with anyio.create_task_group() as watching:
            watching.start_soon(_runner_templates, api, seen, shells, before)
            with anyio.fail_after(RUNNER_TIMEOUT):
                said = await _central(
                    central, "nix-build", "--no-out-link", "--expr", expr("nixkube-runner", f'"{FARM_FEATURE}"')
                )
                fixed = await _central(central, "nix-build", "--no-out-link", "--expr", _fixed(busybox))
            watching.cancel_scope.cancel()
    finally:
        await _label_userns(api, "true")
    if not seen or not all(seen.values()):
        raise MachineError(f"[cp] the build pods {seen} are not all runner build pods")
    out = next(line for line in reversed(said.splitlines()) if line.startswith("/nix/store/"))
    built = dict(field.partition("=")[::2] for field in (await _central(central, "cat", out)).split())
    wrong = {name: built.get(name) for name, value in RUNNER_EXPECTED.items() if built.get(name) != value}
    if wrong:
        raise MachineError(f"[cp] the runner's build in {sorted(seen)} saw {built}, not {RUNNER_EXPECTED}: {wrong}")
    print(f"[nixkube] the runner built in Nix's sandbox: {built}", flush=True)
    fixed_out = next(line for line in reversed(fixed.splitlines()) if line.startswith("/nix/store/"))
    if await _central(central, "cat", fixed_out) != FIXED_TEXT:
        raise MachineError(f"[cp] the runner's fixed-output build {fixed_out} holds the wrong text")
    print(f"[nixkube] the runner built a fixed-output derivation: {fixed_out}", flush=True)
    # The shell lists the store before it opens `$out`: the output is not there yet.
    store = set(filter(None, built.get("store", "").split(",")))
    sandbox = await _sandbox_store(central, busybox, shells)
    if store != sandbox:
        raise MachineError(
            f"[cp] the runner's /nix/store is not Nix's sandbox store: {len(store - sandbox)} extra"
            f" {sorted(store - sandbox)[:10]}, {len(sandbox - store)} missing {sorted(sandbox - store)}"
        )
    print(f"[nixkube] the runner's /nix/store holds what Nix's sandbox does: {len(store)} paths", flush=True)
    # The runner's terminal keeps the order of stdout and stderr; two pipes did not (measured).
    lines = [line for line in said.splitlines(keepends=True) if "to-std" in line or "again-std" in line]
    if lines != ["to-stdout\n", "to-stderr\n", "again-stdout\n"]:
        raise MachineError(f"[cp] the client got the runner's output as {lines!r}:\n{said}")
    print(f"[nixkube] the client got the runner's output in order: {lines!r}", flush=True)
    # The pod's own store sends no probe build: the runner runs the job's alone.
    if "probe_crashed" in said:
        raise MachineError(f"[cp] the runner build pod's store probed through the runner:\n{said}")


async def _unstarted_runner(api: kr8s.asyncio.Api, cp: Machine, sandboxed: str, command: list[str]) -> str:
    """Why a container `runner` that mounts what the runner's template does, no `/nix` among it, did not run.

    *sandboxed* is the container the pod names for the sandbox. The answer is the message of the waiting or
    the terminated state; a container that ran its command is an error.
    """
    central = raw(await Pod.get("pynixd-0", namespace=NAMESPACE, api=api))
    image = central["spec"]["containers"][0]["image"]
    etc = [
        {"name": "build", "mountPath": f"/etc/{name}", "subPath": f"runner/etc/{name}"}
        for name in ("passwd", "group", "hosts", "nsswitch.conf")
    ]
    pod = Pod(
        {
            "metadata": {
                "generateName": "buildpods-runner-",
                "namespace": NAMESPACE,
                # As the runner's template: no store injection for the pod, which gave this runner one (measured).
                "annotations": {SANDBOX_ANNOTATION: sandboxed, FARM_ANNOTATION: "nix", "nixkube/pod-exclude": "true"},
            },
            "spec": {
                "restartPolicy": "Never",
                "automountServiceAccountToken": False,
                "containers": [
                    {
                        "name": "runner",
                        "image": image,
                        "imagePullPolicy": "Never",
                        "command": command,
                        "volumeMounts": etc,
                    }
                ],
                "volumes": [{"name": "build", "emptyDir": {}}],
            },
        },
        api=api,
    )
    await pod.create()

    def states() -> list[dict[str, Any]]:  # Any: the API's container state, one of three shapes
        return [s.get("state", {}) for s in raw(pod).get("status", {}).get("containerStatuses", [])]

    async def ended() -> tuple[bool, str]:
        await pod.refresh()
        found = states()
        done = any(s.get("waiting", {}).get("reason") in NOT_STARTED or "terminated" in s for s in found)
        return done, json.dumps(found)

    try:
        await until("the runner is created or refused", ended, POD_TIMEOUT, cp)
        found = states()
        if any(s.get("terminated", {}).get("exitCode") == 0 for s in found):
            raise MachineError(f"[cp] the runner ran {command}: {found}")
        return " ".join(s.get(kind, {}).get("message", "") for s in found for kind in ("waiting", "terminated"))
    finally:
        await pod.delete()


async def _check_runner_gate(api: kr8s.asyncio.Api, cp: Machine, settings: Settings) -> None:
    """A runner the NRI plugin did not prepare runs no builder, so the sandbox fails closed.

    - The kubelet starts the runner even when the controller's postStart hook fails, with a directory for each
      missing subPath file: the plugin refuses to create it.
    - containerd creates the runner with no adjustment when the plugin is gone or late (nri `plugin.go:1022`):
      the runner mounts no store of its own, so its builder, a store path, does not exist. A pod that names
      another container for the sandbox stands for that: stopping the plugin stops the CSI driver as well.

    `_check_runner_build` is the control: a runner the plugin prepared builds.
    """
    said = await _unstarted_runner(api, cp, "runner", ["/never-runs"])
    if "not the files" not in said:
        raise MachineError(f"[cp] the NRI plugin did not refuse a runner without its controller's files: {said}")
    print(f"[nixkube] a runner without its controller's files does not start: {said}", flush=True)
    builder = f"{settings['busybox']}/bin/true"
    said = await _unstarted_runner(api, cp, "another", [builder])
    if builder not in said or "no such file" not in said:
        raise MachineError(f"[cp] a runner without the NRI plugin's store did not fail on its builder: {said}")
    print(f"[nixkube] a runner without the NRI plugin's store has no builder: {said}", flush=True)


def _ran(pod: Pod) -> bool:
    return any("terminated" in s.get("state", {}) for s in raw(pod)["status"].get("containerStatuses", []))


def _waiting(pod: Pod) -> list[str]:
    return [s.get("state", {}).get("waiting", {}).get("reason", "") for s in raw(pod)["status"]["containerStatuses"]]


async def _holds(node: Machine, settings: Settings) -> None:
    path = f"{SECCOMP_DIR}/{settings['buildPodSeccompProfile']}"
    await node.succeed(f"cmp {path} {settings['buildPodSeccomp']}")
    print(f"[nixkube] {node.name} holds {path}", flush=True)


async def _set_mode(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, *, enabled: bool) -> None:
    """Set `BUILD_PODS_ENABLED` on the node DaemonSet, and wait until every node runs the new pod."""
    daemonset = await DaemonSet.get(settings["nodeDaemonSet"], namespace=NAMESPACE, api=api)
    containers = raw(daemonset)["spec"]["template"]["spec"]["containers"]
    index = next(i for i, c in enumerate(containers) if c["name"] == "nix-node")
    env = next(i for i, e in enumerate(containers[index]["env"]) if e["name"] == "BUILD_PODS_ENABLED")
    path = f"/spec/template/spec/containers/{index}/env/{env}"
    # A JSON patch with a test: a merge patch would replace the whole container list.
    await daemonset.patch(
        [
            {"op": "test", "path": f"{path}/name", "value": "BUILD_PODS_ENABLED"},
            {"op": "replace", "path": f"{path}/value", "value": "true" if enabled else "false"},
        ],
        type="json",
    )

    async def rolled() -> tuple[bool, str]:
        await daemonset.refresh()
        generation = raw(daemonset)["metadata"]["generation"]
        status = raw(daemonset).get("status", {})
        want = status.get("desiredNumberScheduled", 0)
        done = (
            status.get("observedGeneration") == generation
            and want > 0
            and status.get("updatedNumberScheduled") == want
            and status.get("numberReady") == want
            and status.get("numberAvailable") == want
        )
        return done, json.dumps(status)

    await until(f"the node DaemonSet with BUILD_PODS_ENABLED={enabled}", rolled, ROLL_TIMEOUT, cp)


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    nodes = [vms.cp, vms.worker]
    api = await cluster(vms)

    for name, value, policy in (("pynixd-build", -2, "Never"), ("pynixd-build-nested", -1, "PreemptLowerPriority")):
        priority = raw(await PriorityClass.get(name, api=api))
        if priority.get("value") != value or priority.get("preemptionPolicy") != policy:
            raise MachineError(f"[cp] the PriorityClass {name} is not {value} and {policy}: {priority}")
        print(f"[nixkube] the PriorityClass {name} is {value}, {policy}", flush=True)

    for node in nodes:
        await _holds(node, settings)
    pod, logs = await _profile_pod(api, cp, settings)
    if "Hello, world!" not in logs:
        raise MachineError(
            f"[cp] a pod with the build pods' seccomp profile did not run hello: {_waiting(pod)}\n{logs}"
        )
    print("[nixkube] a pod with the build pods' seccomp profile runs", flush=True)

    await _set_mode(api, cp, settings, enabled=False)
    for node in nodes:

        async def gone(node: Machine = node) -> tuple[bool, str]:
            done = await node.execute(f"test -e {SECCOMP_DIR}/nixkube")
            return done.returncode != 0, f"{SECCOMP_DIR}/nixkube still on {node.name}"

        await until(f"{node.name} removes the profile", gone, ROLL_TIMEOUT, cp)
    print("[nixkube] with the mode off, every node removed the profile", flush=True)

    pod, logs = await _profile_pod(api, cp, settings)
    if _ran(pod):
        raise MachineError(f"[cp] a pod with a removed seccomp profile still ran:\n{logs}")
    print(f"[nixkube] without the profile the pod does not start: {_waiting(pod)}", flush=True)

    await _set_mode(api, cp, settings, enabled=True)
    for node in nodes:
        await _holds(node, settings)

    await _check_farm(api, cp, settings)
    await _check_central_farm_build(api, settings, nodes)
    await _check_seen_store(api, cp, settings)
    await _check_sandbox_store(api, cp, settings)
    await _check_runner_label(api)
    await _check_runner_build(api, settings)
    await _check_runner_gate(api, cp, settings)
