"""A node whose state has the project's old name gets a nixkube that knows the new one.

`pkgs/nixkube/src/migrate.py` moves the state when the node pod starts, under running pods. This puts the state of
the cp node back under the old names, as an older nixkube leaves it, and starts the node pod:

  - nothing has the old name after: no directory, no mount, no link in `gcroots/auto`
  - the pods that ran through it still read every file of their stores: a composefs and a farm `/nix` from NRI, a
    CSI farm, and the resident
  - the collector keeps their paths. Each pod names one path that nothing else roots, in an argument: Nix reads
    the roots of a process from its environment and its open files, and not from there. An unrooted path goes in
    the same collection, so a kept one is rooted and not missed
  - unpublish and the sweeps find what moved: no volume, root or directory stays after the pods

On a host-store node, also: the directory of nixkube's socket is the same one, which a workload that mounts it
needs, and the old default of `hostMountPath` is retired once nothing mounts from it.
"""

import json
from typing import Any

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import DaemonSet, Pod
from nixkube_uml import (
    NAMESPACE,
    NODE_CONTAINER,
    NODE_LABELS,
    READY_TIMEOUT,
    Settings,
    check_reconciled,
    check_resident,
    cluster,
    delete,
    listed,
    logs,
    pod_summary,
    probe,
    raw,
    set_node_env,
)
from vivarium_k8s import CALL_TIMEOUT, until
from vivarium_runner import Machine, MachineError, Machines

OLD = "/nix/var/nix-csi"
NEW = "/nix/var/nixkube"
OLD_ROOTS = "/nix/var/nix/gcroots/nix-csi"
NEW_ROOTS = "/nix/var/nix/gcroots/nixkube"
AUTO = "/nix/var/nix/gcroots/auto"
OLD_STORE = "/var/lib/nix-csi"
OLD_STORE_USER = "/run/old-store-user"
# Not `wait-req.sock` and `wait-pub.sock`, which NRI always had under the new name.
STATE = ("volumes", "containers", "pod-stores", "daemon-socket", "root")

GC_TIMEOUT = 5 * 60
NOWHERE = "nixkube.nixidae.org/nowhere"
FARM_MOUNT = "/mnt/csi"


def _root(settings: Settings) -> str:
    """Where the node pod's / is on the node, for a path under /nix."""
    return "" if settings["hostStore"] else settings["hostMountPath"].rstrip("/")


async def _in_node(cp: Machine, script: str, timeout: int = 120) -> str:
    """*script* in the node pod, whose /nix is nixkube's store."""
    return (await cp.succeed(f"crictl exec {NODE_CONTAINER} /bin/sh -c '{script}'", timeout=timeout)).stdout


async def _loose(cp: Machine, name: str) -> str:
    """A new path in nixkube's store that no root names."""
    return (await _in_node(cp, f"echo {name} > /tmp/{name} && nix-store --store local --add /tmp/{name}")).strip()


async def _node_pods_down(api: kr8s.asyncio.Api, cp: Machine, daemonset: DaemonSet) -> None:
    await daemonset.patch({"spec": {"template": {"spec": {"nodeSelector": {NOWHERE: "true"}}}}})

    async def gone() -> tuple[bool, str]:
        pods = await listed(Pod, api, namespace=NAMESPACE, label_selector=NODE_LABELS)
        return not pods, pod_summary(pods)

    await until("the node pods to go", gone, READY_TIMEOUT, cp)


async def _node_pods_up(cp: Machine, daemonset: DaemonSet) -> None:
    await daemonset.patch({"spec": {"template": {"spec": {"nodeSelector": {NOWHERE: None}}}}})

    async def ready() -> tuple[bool, str]:
        await daemonset.refresh()
        status = raw(daemonset).get("status", {})
        want = status.get("desiredNumberScheduled", 0)
        done = (
            status.get("observedGeneration") == raw(daemonset)["metadata"]["generation"]
            and want > 0
            and status.get("updatedNumberScheduled") == want
            and status.get("numberReady") == want
        )
        return done, json.dumps(status)

    await until("the node pods to be Ready", ready, READY_TIMEOUT, cp)


async def _start(api: kr8s.asyncio.Api, cp: Machine, name: str, spec: dict[str, Any]) -> Pod:
    # dict[str, Any]: a pod spec, as the API server takes it.
    spec |= {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 1,
        "nodeSelector": {"kubernetes.io/hostname": cp.name},
    }
    pod = Pod({"metadata": {"name": name, "namespace": NAMESPACE}, "spec": spec}, api=api)
    await pod.create()

    async def running() -> tuple[bool, str]:
        await pod.refresh()
        status = raw(pod).get("status", {})
        return status.get("phase") == "Running", json.dumps(status)

    await until(f"pod {name}", running, READY_TIMEOUT, cp)
    return pod


def _sleeps(settings: Settings, path: str) -> list[str]:
    """A command that names *path* and leaves it out of the running process: it is `$0` of a shell that is gone."""
    bin_ = f"{settings['busybox']}/bin"
    return [f"{bin_}/sh", "-c", f"exec {bin_}/sleep infinity", path]


async def _nri_pod(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, name: str, path: str) -> Pod:
    container = {
        "name": "main",
        "image": "ghcr.io/nixidae/nixkube/scratch:1.0.2",
        "imagePullPolicy": "Never",
        "command": _sleeps(settings, path),
    }
    return await _start(api, cp, name, {"containers": [container]})


async def _csi_farm_pod(api: kr8s.asyncio.Api, cp: Machine, settings: Settings, name: str, path: str) -> Pod:
    spec = json.loads(await anyio.Path(settings["probeRo"]).read_text())["spec"]["template"]["spec"]
    (container,) = (c for c in spec["containers"] if c["name"] == "csi")
    spec["containers"] = [container | {"name": "main", "command": _sleeps(settings, path)}]
    (volume,) = spec["volumes"]
    volume["csi"]["volumeAttributes"]["presentation"] = "farm"
    return await _start(api, cp, name, spec)


async def _nix_type(pod: Pod, settings: Settings, point: str) -> str:
    """The filesystem at *point* in the pod, as its mount table has it."""
    said = (await pod.exec([f"{settings['busybox']}/bin/cat", "/proc/self/mountinfo"], timeout=CALL_TIMEOUT)).stdout
    for line in said.decode().splitlines():
        fields = line.split()
        if fields[4] == point:
            return str(fields[fields.index("-") + 1])
    raise MachineError(f"[cp] {pod.name} has no mount at {point}:\n{said.decode()}")


async def _reads(pod: Pod, settings: Settings, path: str, store: str) -> None:
    """The pod reads its own path, and every file of its store."""
    bin_ = f"{settings['busybox']}/bin"
    here = path.replace("/nix/store", store, 1)
    script = f"{bin_}/find {store} -type f -exec {bin_}/cat {{}} + > /dev/null && {bin_}/cat {here}"
    done = await pod.exec([f"{bin_}/sh", "-c", script], check=False, timeout=CALL_TIMEOUT)
    said = done.stdout.decode().strip()
    if done.returncode != 0 or said != path.partition("-")[2]:
        raise MachineError(
            f"[cp] {pod.name} lost files of its store {store}: rc={done.returncode}, {path} says {said!r},"
            f" stderr:\n{done.stderr.decode()}"
        )


def _put_back(settings: Settings) -> str:
    """The node's state under the old names. `--no-copy`: a rename, as the move itself is, or an error."""
    root = _root(settings)
    return f"""
    set -eu
    mkdir -p {root}{OLD}
    for name in {" ".join(STATE)}; do
      [ ! -e {root}{NEW}/$name ] || mv --no-copy {root}{NEW}/$name {root}{OLD}/$name
    done
    mv --no-copy {root}{NEW_ROOTS} {root}{OLD_ROOTS}
    for link in {root}{AUTO}/*; do
      target=$(readlink "$link")
      case "$target" in
        {NEW}/*) ln -sfn "{OLD}${{target#{NEW}}}" "$link" ;;
        {NEW_ROOTS}/*) ln -sfn "{OLD_ROOTS}${{target#{NEW_ROOTS}}}" "$link" ;;
      esac
    done
    """


async def _old_names(cp: Machine, settings: Settings) -> list[str]:
    """Each directory, indirect root and mount of the node that has the old name."""
    root = _root(settings)
    said = await cp.succeed(
        f"""
        for path in {root}{OLD} {root}{OLD_ROOTS}; do [ ! -e "$path" ] || echo "directory $path"; done
        for link in {root}{AUTO}/*; do
          case "$(readlink "$link")" in *nix-csi*) echo "link $link -> $(readlink "$link")" ;; esac
        done
        awk '$4 ~ /\\/var\\/nix-csi/ || $5 ~ /\\/var\\/nix-csi/ {{ print "mount", $4, $5 }}' /proc/1/mountinfo
        """
    )
    return said.stdout.splitlines()


async def _collect(cp: Machine, settings: Settings, loose: str, used: dict[str, str]) -> None:
    """The collector takes *loose* and none of *used*, a path by the pod that uses it."""
    if settings["hostStore"]:
        # The guest's own Nix, on the guest's own store. Not a whole collection: later phases need what is in it.
        dead = (await cp.succeed("nix-store --gc --print-dead", timeout=GC_TIMEOUT)).stdout.split()
        await cp.succeed(f"nix-store --delete {loose}")
        for path in used.values():
            await cp.execute(f"nix-store --delete {path}")
    else:
        dead = (await _in_node(cp, "nix-store --store local --gc --print-dead", GC_TIMEOUT)).split()
        said = await _in_node(cp, "nix-store --store local --gc 2>&1", GC_TIMEOUT)
        print(f"[nixkube] a whole collection of the node's store: {said.splitlines()[-1]}", flush=True)
    if loose not in dead:
        raise MachineError(f"[cp] the collector kept {loose}, which nothing roots: this proves nothing")
    root = _root(settings)
    for pod, path in used.items():
        if path in dead:
            raise MachineError(f"[cp] the collector takes {path}, which the running pod {pod} uses")
        assert await cp.files.exists(f"{root}{path}"), f"{root}{path} is not there"
    if await cp.files.exists(f"{root}{loose}"):
        raise MachineError(f"[cp] the collector left {loose}")
    print(f"[nixkube] the collector took {loose} and kept {', '.join(used)}", flush=True)


async def _until_unrooted(cp: Machine, settings: Settings, path: str) -> None:
    """Not by a delete: a dead composefs image still refers to the path, and Nix then deletes neither."""
    command = f"nix-store --query --roots {path}"
    if not settings["hostStore"]:
        command = f"crictl exec {NODE_CONTAINER} nix-store --store local --query --roots {path}"

    async def unrooted() -> tuple[bool, str]:
        roots = (await cp.succeed(command, timeout=120)).stdout.strip()
        return not roots, roots

    await until(f"nothing to root {path}", unrooted, READY_TIMEOUT, cp)


async def _old_store_retires(cp: Machine) -> None:
    async def gone() -> tuple[bool, str]:
        done = await cp.execute(f"test -e {OLD_STORE}")
        return done.returncode != 0, f"{OLD_STORE} is still there"

    async def held() -> tuple[bool, str]:
        said = (await _node_log(cp)).splitlines()
        lines = [line for line in said if "old_store_in_use" in line and OLD_STORE in line]
        return bool(lines), lines[-1] if lines else "not looked at yet"

    await until(f"nixkube to see that {OLD_STORE} is in use", held, READY_TIMEOUT, cp)
    await cp.succeed(f"test -e {OLD_STORE_USER}/file && umount {OLD_STORE_USER}")
    await until(f"{OLD_STORE} to be retired", gone, READY_TIMEOUT, cp)
    print(f"[nixkube] {OLD_STORE} went once nothing mounted from it", flush=True)


async def _node_log(cp: Machine) -> str:
    return (await cp.succeed(f"crictl logs {NODE_CONTAINER} 2>&1")).stdout


async def test(vms: Machines) -> None:
    cp, settings = vms.cp, vms.settings
    api = await cluster(vms)
    root = _root(settings)
    daemonset = await DaemonSet.get(settings["nodeDaemonSet"], namespace=NAMESPACE, api=api)

    paths = {name: await _loose(cp, name) for name in ("migrate-nri", "migrate-nri-farm", "migrate-csi-farm")}
    nri = await _nri_pod(api, cp, settings, "migrate-nri", paths["migrate-nri"])

    # The bind farm, which a kernel without composefs gets.
    await _node_pods_down(api, cp, daemonset)
    await set_node_env(daemonset, "NRI_COMPOSEFS", "false")
    await _node_pods_up(cp, daemonset)
    farm = await _nri_pod(api, cp, settings, "migrate-nri-farm", paths["migrate-nri-farm"])
    csi = await _csi_farm_pod(api, cp, settings, "migrate-csi-farm", paths["migrate-csi-farm"])

    presented = await _nix_type(nri, settings, "/nix")
    if settings["nriComposefs"] and presented != "overlay":
        raise MachineError(f"[cp] {nri.name} has no composefs /nix: {presented}")
    if await _nix_type(farm, settings, "/nix") == "overlay":
        raise MachineError(f"[cp] {farm.name} has no bind farm at /nix")
    stores = [(nri, "/nix/store"), (farm, "/nix/store"), (csi, f"{FARM_MOUNT}/store")]

    async def every_pod_reads(why: str) -> None:
        for pod, store in stores:
            await _reads(pod, settings, paths[pod.name], store)
        await check_resident(api, cp, settings, why)

    await every_pod_reads("a node pod with bind farms")

    await _node_pods_down(api, cp, daemonset)
    await set_node_env(daemonset, "NRI_COMPOSEFS", "true" if settings["nriComposefs"] else "false")
    await cp.succeed(_put_back(settings))
    before = await _old_names(cp, settings)
    for kind in ("directory", "link", "mount"):
        if not any(line.startswith(kind) for line in before):
            raise MachineError(f"[cp] no {kind} has the old name, so there is nothing to move:\n{before}")
    if settings["hostStore"]:
        socket_directory = (await cp.succeed(f"stat --format %i {OLD}/daemon-socket")).stdout
        await cp.succeed(
            f"mkdir -p {OLD_STORE}/nix/store/x {OLD_STORE_USER} && touch {OLD_STORE}/nix/store/x/file"
            f" && mount --bind {OLD_STORE}/nix/store/x {OLD_STORE_USER}"
        )
    print(f"[nixkube] the node's state has the old names, {len(before)} of them", flush=True)

    await _node_pods_up(cp, daemonset)
    said = await _node_log(cp)
    if "migrate_done" not in said:
        raise MachineError(f"[cp] the node pod moved nothing:\n{said}")
    if left := await _old_names(cp, settings):
        raise MachineError(f"[cp] {len(left)} old names are left:\n" + "\n".join(left))
    print("[nixkube] nothing on the node has the old name", flush=True)

    await every_pod_reads("the move")
    await _collect(cp, settings, await _loose(cp, "migrate-loose"), paths)
    await every_pod_reads("a collection")
    print("[nixkube] every pod reads its store after the move and a collection", flush=True)

    if settings["hostStore"]:
        if (await cp.succeed(f"stat --format %i {NEW}/daemon-socket")).stdout != socket_directory:
            raise MachineError("[cp] the socket's directory is another one, so a workload that mounts it lost it")
        await _old_store_retires(cp)

    for pod, _ in stores:
        await delete(pod, cp)
    await check_reconciled(cp, settings, "the pods from before the move are deleted")
    for path in paths.values():
        await _until_unrooted(cp, settings, path)
    if farms := (await cp.execute(f"grep -E '{root}{NEW}/(volumes|containers)/' /proc/1/mountinfo")).stdout.strip():
        live = [line for line in farms.splitlines() if "/nix/store" in line.split()[4]]
        if live:
            raise MachineError("[cp] the farm's mounts outlived its pod:\n" + "\n".join(live[:5]))
    print("[nixkube] the pods left nothing: no volume, root, mount or path", flush=True)

    # The worker had no old name. Its pod started the same way, and moved nothing.
    for pod in await listed(Pod, api, namespace=NAMESPACE, label_selector=NODE_LABELS):
        if raw(pod)["spec"]["nodeName"] != cp.name and "migrate_started" in await logs(pod, "nix-node"):
            raise MachineError(f"[{raw(pod)['spec']['nodeName']}] a node with no old name moved something")
    await probe(api, cp, settings, "the state moved")
