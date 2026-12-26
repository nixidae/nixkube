"""Two central pods on one PostgreSQL lease: the holder steers the `pynixd` Service.

pynixd's `docs/design/kubernetes-ha-routing.md`. nixkube deploys the pair with `nixkube.pynixd.replicas = 2`, the
`central-ha` variant in ../../default.nix. Both pods are Ready (readiness is `/healthz`), so a StatefulSet rollout
goes on past its first pod. The Service has no selector: the lease holder writes its EndpointSlice.

A standby serves no SSH, so a client that reaches central on every try through the Service's address reached the
holder each time; a selector over both pods would send about half the tries to the standby. The control dials the
standby's own address and is refused.

    nix run --file . internal.ciMatrix.central-ha.driver -- --out ./o
"""

import json
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import Pod, StatefulSet
from nixkube_ci import central_build, central_client, central_drv, check_central_builds, run, scheduled, wait_for_pods
from nixkube_uml import NAMESPACE, cluster, listed, raw
from vivarium_k8s import KUBE_DNS, KUBE_PROXY, bring_up, kubeconfig_path, until
from vivarium_runner import GuestTimeout, Machine, Machines

PYNIXD = {"app.kubernetes.io/component": "pynixd"}
CONFIG_ANNOTATION = "nixkube/pynixd-config"
"""`nix/pod-config.nix`: pynixd's settings, part of each revision of the pod template."""
CONFIG_FILE = "/etc/pynixd-config/config.json"
NODE_BUILDER = {"app.kubernetes.io/component": "node-builder"}
ROOM = {"app.kubernetes.io/component": "node-builder-room"}
ROOM_BASE = "1Mi"
"""What a placeholder asks for with no build on its node (`kubenix/node-builders.nix`)."""
LONG_SECONDS = 240
"""The build across a takeover: longer than the freeze, the takeover and the thawed pod's exit."""
TRIES = 10
RELEASE_SECONDS = 12.0
"""Under the 25 s a kill takes: the release, the standby's store open, its first slice write."""
KILLED = 15.0
"""The lease's `ttl`: a standby takes no lease of a holder that renewed less than this ago."""
TAKEOVER = 60.0
"""Longer than the lease's `ttl` plus `grace` (25 s by default) and a pod's start."""
REDIAL = KILLED + 5
"""A node builder leaves a silent holder one `ttl` after it froze, before the takeover; then one dial. At pynixd's own
keepalive, 15 s x 4, it came 60 s after the takeover (nixidae/nixidae#2216)."""

type Manifest = dict[str, Any]


async def get(api: kr8s.asyncio.Api, version: str, url: str) -> Manifest | None:
    async with api.call_api("GET", version=version, url=url, namespace=NAMESPACE, raise_for_status=False) as response:
        if response.status_code == 404:
            return None
        response.raise_for_status()
        answer: Manifest = response.json()
    return answer


async def routed(api: kr8s.asyncio.Api) -> tuple[str, str] | None:
    """The pod and address the `pynixd` Service's slice names ready, if one."""
    live = await get(api, "discovery.k8s.io/v1", "endpointslices/pynixd-holder")
    for endpoint in (live or {}).get("endpoints") or []:
        if endpoint.get("conditions", {}).get("ready"):
            return endpoint["targetRef"]["name"], endpoint["addresses"][0]
    return None


async def pods(api: kr8s.asyncio.Api) -> dict[str, str]:
    """Each running pynixd pod's address, by name."""
    found = await listed(Pod, api, namespace=NAMESPACE, label_selector=PYNIXD)
    return {
        p.name: raw(p)["status"].get("podIP", "")
        for p in found
        if raw(p)["status"].get("phase") == "Running" and not raw(p)["metadata"].get("deletionTimestamp")
    }


async def holder(api: kr8s.asyncio.Api, cp: Machine, after: int = 0) -> tuple[str, str, int]:
    """Wait until a holder of an epoch above *after* serves: the slice names a running pod, ready, and the Lease the
    same pod with that epoch. Answers the pod, its address and the epoch.

    By epoch, not by pod: a StatefulSet recreates a deleted pod under its old name, and a killed container restarts
    in its pod at the same address. Either may take the lease.
    """

    async def settled() -> tuple[bool, str]:
        route = await routed(api)
        running = await pods(api)
        spec = ((await get(api, "coordination.k8s.io/v1", "leases/pynixd")) or {}).get("spec", {})
        held_by, epoch = spec.get("holderIdentity"), spec.get("leaseTransitions", 0)
        ok = route is not None and epoch > after and held_by == route[0] and running.get(route[0]) == route[1]
        return ok, f"slice {route}, lease {held_by} epoch {epoch}, pods {running}"

    await until("the holder's slice", settled, TAKEOVER * 2, cp)
    route = await routed(api)
    spec = ((await get(api, "coordination.k8s.io/v1", "leases/pynixd")) or {}).get("spec", {})
    if route is None:
        raise AssertionError("the slice names no ready pod")
    return route[0], route[1], spec["leaseTransitions"]


async def served(cp: Machine, nix: str, store: str) -> None:
    for attempt in range(TRIES):
        done = await cp.execute(f"{nix} store info --store {store}", timeout=20)
        if done.returncode != 0:
            raise AssertionError(
                f"try {attempt + 1} of {TRIES} through the Service failed:\n{done.stdout}\n{done.stderr}"
            )


async def check_routing(api: kr8s.asyncio.Api, cp: Machine, nix: str, store: str) -> str:
    name, address, _ = await holder(api, cp)
    standby = {pod: ip for pod, ip in (await pods(api)).items() if pod != name}
    print(f"[test] {name} ({address}) holds the lease; standby {standby}")
    await served(cp, nix, store)
    print(f"[test] {TRIES} of {TRIES} clients through the Service reached the holder")
    for pod, ip in standby.items():
        direct = store.replace(store.split("@", 1)[1].split("?", 1)[0], ip)
        done = await cp.execute(f"{nix} store info --store {direct}", timeout=20)
        if done.returncode == 0:
            raise AssertionError(f"the standby {pod} at {ip} served a client: a selector over both pods would too")
        print(f"[test] control: the standby {pod} at {ip} refuses a client")
    return name


def find_container(pod: str) -> str:
    return f"crictl ps --pod $(crictl pods --namespace {NAMESPACE} --name '^{pod}$' -q) --name '^pynixd$' -q"


async def kill_container(cp: Machine, pod: str) -> None:
    """SIGKILL of the pod's pynixd, with no SIGTERM first: a pod delete sends SIGTERM even with no grace."""
    await cp.succeed(f"crictl stop --timeout 0 $({find_container(pod)})", timeout=60)


async def container_cgroup(cp: Machine, pod: str) -> str:
    """The cgroup v2 directory of the pod's pynixd container."""
    pid = (
        await cp.succeed(f"crictl inspect --output go-template --template '{{{{.info.pid}}}}' $({find_container(pod)})")
    ).stdout.strip()
    line = (await cp.files.read_text(f"/proc/{pid}/cgroup")).strip()
    return "/sys/fs/cgroup" + line.split("::", 1)[1]


async def restarts(api: kr8s.asyncio.Api, pod: str) -> int:
    found = await Pod.get(pod, namespace=NAMESPACE, api=api)
    statuses: list[Manifest] = raw(found)["status"].get("containerStatuses") or []
    return sum(s.get("restartCount", 0) for s in statuses if s.get("name") == "pynixd")


async def check_freeze(
    api: kr8s.asyncio.Api,
    cp: Machine,
    nix: str,
    store: str,
    while_frozen: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """A frozen holder (a hung process, a node cut off) loses the lease to the other pod; thawed, it exits and
    returns as a standby. *while_frozen* gets the new holder once it serves, before the thaw.

    A kill cannot show this: the kubelet restarts a killed container at once, and the restarted process races the
    standby for the lease at its expiry. The freeze keeps the holder alive and silent past the expiry, under the
    60 s the liveness probe needs to act.
    """
    name, old, epoch = await holder(api, cp)
    before = await restarts(api, name)
    cgroup = await container_cgroup(cp, name)
    started = time.monotonic()
    await cp.files.write_kernel(f"{cgroup}/cgroup.freeze", "1")
    try:
        new, address, taken = await holder(api, cp, after=epoch)
        seconds = time.monotonic() - started
        print(
            f"[test] freeze: {name} ({old}, epoch {epoch}) frozen, {new} ({address}) took epoch {taken}"
            f" after {seconds:.1f} s"
        )
        if new == name:
            raise AssertionError(f"freeze: the frozen {name} holds epoch {taken}")
        if not KILLED <= seconds <= TAKEOVER:
            raise AssertionError(f"freeze: the takeover took {seconds:.1f} s, not between {KILLED:g} and {TAKEOVER:g}")
        await served(cp, nix, store)
        if while_frozen is not None:
            await while_frozen(new)
    finally:
        await cp.files.write_kernel(f"{cgroup}/cgroup.freeze", "0")

    async def returned() -> tuple[bool, str]:
        count = await restarts(api, name)
        route = await routed(api)
        return count > before and route == (new, address), f"{name} restarts {count} (was {before}), slice {route}"

    await until("the thawed holder's exit", returned, TAKEOVER * 2, cp)
    await wait_for_pods(api, cp, PYNIXD)
    exits = [line async for line in (await Pod.get(name, namespace=NAMESPACE, api=api)).logs(previous=True)]
    if not any("lease_lost_exiting" in line for line in exits):
        raise AssertionError(f"the thawed {name} restarted without lease_lost_exiting:\n" + "\n".join(exits[-20:]))
    after_new, _, after_epoch = await holder(api, cp)
    if (after_new, after_epoch) != (new, taken):
        raise AssertionError(f"the thawed {name} moved the lease: {after_new} epoch {after_epoch}")
    await served(cp, nix, store)
    print(f"[test] thawed: {name} logged lease_lost_exiting, restarted, and {new} still holds epoch {taken}")


async def node_builders(api: kr8s.asyncio.Api) -> set[str]:
    found = await listed(Pod, api, namespace=NAMESPACE, label_selector=NODE_BUILDER)
    return {p.name for p in found if raw(p)["status"].get("phase") == "Running"}


async def registered(api: kr8s.asyncio.Api, central: str, builders: set[str]) -> set[str]:
    """The node builders that registered at the central pod *central* since its container started."""
    pod = await Pod.get(central, namespace=NAMESPACE, api=api)
    lines = [line async for line in pod.logs(container="pynixd")]
    return {name for name in builders if any("reverse_store_added" in line and name in line for line in lines)}


async def sleeping(vms: Machines, marker: str) -> int:
    """How many processes run `sleep {marker}`, on every node: a node builder's build."""
    return sum([await vm.proc.count(f"sleep {marker}") for vm in vms.values()])


async def check_node_build(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest, what: str) -> None:
    """A build that asks for no feature runs on a node builder: central starts no build pod for it."""
    nix, store = await central_client(api, cp)
    drv = await central_drv(
        api, cp, settings, name=f"node-build-{time.time_ns()}", script="echo built > $out", features=[]
    )
    before = {raw(e)["involvedObject"]["name"] for e in await scheduled(api)}
    began = time.monotonic()
    await cp.succeed(central_build(nix, store, drv), timeout=300)
    if made := {raw(e)["involvedObject"]["name"] for e in await scheduled(api)} - before:
        raise AssertionError(f"{what}: a build with no feature went to a build pod: {sorted(made)}")
    print(f"[test] {what}: a node builder built {drv} in {time.monotonic() - began:.1f} s")


async def check_node_builder_takeover(
    api: kr8s.asyncio.Api, vms: Machines, cp: Machine, settings: Manifest, nix: str, store: str
) -> None:
    """A build runs on a node builder while its central pod freezes. nixidae/nixidae#2198.

    The builder's SSH connection to the frozen pod stays open, and the frozen pod answers no keepalive. nixkube sets
    the builder's keepalive from the lease's `ttl`, so the builder ends the link and that pod's build, and registers
    at the new holder soon after the takeover. The client, a plain Nix on `ssh-ng`, loses its session with the old
    pod; a pynixd client asks again (docs/design/upgrade-handover.md).
    """
    builders = await node_builders(api)
    if not builders:
        raise AssertionError("no node builder runs")
    first, _, _ = await holder(api, cp)

    async def all_at(central: str) -> tuple[bool, str]:
        found = await registered(api, central, builders)
        return found == builders, f"{sorted(found)} of {sorted(builders)} at {central}"

    await until(f"every node builder registers at {first}", lambda: all_at(first), TAKEOVER, cp)
    marker = f"{LONG_SECONDS}.{secrets.randbelow(10**6):06d}"
    drv = await central_drv(
        api, cp, settings, name=f"across-{secrets.token_hex(3)}", script=f"sleep {marker}; echo > $out", features=[]
    )
    client: list[tuple[int, str]] = []
    seen: dict[str, Any] = {}

    async def build() -> None:
        done = await cp.execute(central_build(nix, store, drv), timeout=LONG_SECONDS + 120)
        client.append((done.returncode, done.stderr[-2000:]))

    async def runs() -> tuple[bool, str]:
        count = await sleeping(vms, marker)
        return count > 0, f"{count} builds"

    async def frozen(new: str) -> None:
        seen["new"], seen["taken"] = new, time.monotonic()
        seen["registered"] = await registered(api, new, builders)
        seen["running"] = await sleeping(vms, marker)

    async with anyio.create_task_group() as building:
        building.start_soon(build)
        await until("the long build runs on a node builder", runs, 120, cp)
        await check_freeze(api, cp, nix, store, while_frozen=frozen)
        new, taken = seen["new"], seen["taken"]
        print(
            f"[test] node builders: at the takeover {len(seen['registered'])} of {len(builders)} had registered at"
            f" {new}, and {seen['running']} processes of the frozen pod's build ran"
        )
        await until(f"every node builder registers at {new}", lambda: all_at(new), REDIAL, cp)
        print(
            f"[test] node builders: every builder registered at {new} {time.monotonic() - taken:.1f} s after it took over"
        )

        async def ended() -> tuple[bool, str]:
            count = await sleeping(vms, marker)
            return count == 0, f"{count} builds"

        await until("the frozen pod's build ends on its node builder", ended, REDIAL, cp)
        print(f"[test] node builders: the frozen pod's build ended {time.monotonic() - taken:.1f} s after the takeover")
    ((code, said),) = client
    print(f"[test] node builders: the plain Nix client of the frozen pod exited {code}: {said.strip()[-300:]}")
    await check_node_build(api, cp, settings, "after the takeover")

    async def rooms_at_base() -> tuple[bool, str]:
        rooms = await listed(Pod, api, namespace=NAMESPACE, label_selector=ROOM)
        asked = {p.name: raw(p)["spec"]["containers"][0]["resources"]["requests"]["memory"] for p in rooms}
        return bool(asked) and set(asked.values()) == {ROOM_BASE}, json.dumps(asked)

    await until("each placeholder gives the builds' memory back", rooms_at_base, 90, cp)
    print("[test] node builders: each placeholder asks for its base again")


async def check_takeover(
    api: kr8s.asyncio.Api,
    cp: Machine,
    nix: str,
    store: str,
    *,
    what: str,
    end: Callable[[str], Awaitable[None]],
    at_least: float = 0.0,
    within: float = TAKEOVER,
) -> float:
    """End the holder with *end*; another instance takes over and serves. Answers the seconds to the new route."""
    name, old, epoch = await holder(api, cp)
    started = time.monotonic()
    await end(name)
    new, address, taken = await holder(api, cp, after=epoch)
    seconds = time.monotonic() - started
    print(
        f"[test] {what}: {name} ({old}, epoch {epoch}) ended, {new} ({address}) took epoch {taken} after {seconds:.1f} s"
    )
    if not at_least <= seconds <= within:
        raise AssertionError(f"{what}: the takeover took {seconds:.1f} s, not between {at_least:g} s and {within:g} s")
    await served(cp, nix, store)
    await wait_for_pods(api, cp, PYNIXD)
    return seconds


async def check_rollout(api: kr8s.asyncio.Api, cp: Machine, nix: str, store: str) -> None:
    """A template change replaces both pods: the rollout goes past the first, and central serves after it."""
    sts = await StatefulSet.get("pynixd", namespace=NAMESPACE, api=api)
    before = {
        p.name: raw(p)["metadata"]["uid"] for p in await listed(Pod, api, namespace=NAMESPACE, label_selector=PYNIXD)
    }
    await sts.patch({"spec": {"template": {"metadata": {"annotations": {"nixkube.test/rollout": str(time.time())}}}}})
    started = time.monotonic()
    failures = 0
    tries = 0

    async def rolled() -> tuple[bool, str]:
        nonlocal failures, tries
        tries += 1
        try:
            done = await cp.execute(f"{nix} store info --store {store}", timeout=10)
            failures += done.returncode != 0
        except GuestTimeout:
            failures += 1
        await sts.refresh()
        status = raw(sts).get("status", {})
        now = {
            p.name: raw(p)["metadata"]["uid"]
            for p in await listed(Pod, api, namespace=NAMESPACE, label_selector=PYNIXD)
        }
        replaced = all(now.get(name) not in {None, uid} for name, uid in before.items())
        ok = replaced and status.get("updatedReplicas") == 2 and status.get("readyReplicas") == 2
        return ok, json.dumps(
            {k: status.get(k) for k in ("updatedReplicas", "readyReplicas", "currentRevision", "updateRevision")}
        )

    await until("the rollout of both pods", rolled, 600, cp)
    await holder(api, cp)
    await served(cp, nix, store)
    print(
        f"[test] the rollout replaced both pods in {time.monotonic() - started:.0f} s;"
        f" {failures} of {tries} client tries failed during it, none after"
    )


async def _config_file(api: kr8s.asyncio.Api, pod: str) -> str:
    """The ``config.json`` that the pynixd container of *pod* reads."""
    found = await Pod.get(pod, namespace=NAMESPACE, api=api)
    return (await found.exec(["cat", CONFIG_FILE], container="pynixd")).stdout.decode()


async def check_rollout_keeps_revisions(api: kr8s.asyncio.Api, cp: Machine, nix: str, store: str) -> None:
    """A pod of the old revision that starts again during a rollout reads the old revision's settings.

    A ConfigMap with a fixed name gave it the new file, and pynixd refuses a store setting it does not know: the old pod
    then never starts, and an `OrderedReady` rollout stops at it (nixidae/nixidae#2215). A `partition` holds pynixd-0
    at the old revision while it starts again, so the check does not race the rollout. The new settings differ in
    `log_level` only, which both revisions take, so the rollout must also end.
    """
    sts = await StatefulSet.get("pynixd", namespace=NAMESPACE, api=api)
    replicas = raw(sts)["spec"]["replicas"]
    old = raw(sts)["spec"]["template"]["metadata"]["annotations"][CONFIG_ANNOTATION]
    level = "INFO" if json.loads(old).get("log_level") == "WARNING" else "WARNING"
    new = json.dumps({**json.loads(old), "log_level": level})
    last = "pynixd-0"
    await sts.patch(
        {
            "spec": {
                "updateStrategy": {"rollingUpdate": {"partition": replicas - 1}},
                "template": {"metadata": {"annotations": {CONFIG_ANNOTATION: new}}},
            }
        }
    )
    await sts.refresh()
    current = raw(sts)["status"]["currentRevision"]
    gone = raw(await Pod.get(last, namespace=NAMESPACE, api=api))["metadata"]["uid"]
    await (await Pod.get(last, namespace=NAMESPACE, api=api)).delete(grace_period=30)

    async def again() -> tuple[bool, str]:
        try:
            pod = raw(await Pod.get(last, namespace=NAMESPACE, api=api))
        except kr8s.NotFoundError:
            return False, f"no {last}"
        revision = pod["metadata"]["labels"].get("controller-revision-hash")
        running = any(c.get("state", {}).get("running") for c in pod["status"].get("containerStatuses", []))
        fresh = pod["metadata"]["uid"] != gone and "deletionTimestamp" not in pod["metadata"]
        return fresh and running, f"{last} {pod['metadata']['uid']} at {revision}"

    await until(f"{last} runs again", again, TAKEOVER, cp)
    pod = raw(await Pod.get(last, namespace=NAMESPACE, api=api))
    if pod["metadata"]["labels"].get("controller-revision-hash") != current:
        raise AssertionError(f"{last} started again at {pod['metadata']['labels']}, not at the old revision {current}")
    said = await _config_file(api, last)
    if json.loads(said) != json.loads(old):
        raise AssertionError(f"{last} of the old revision reads other settings than its revision's: {said[:300]}")
    print(f"[test] revisions: {last}, started again at the old revision, read its own revision's settings")
    await sts.patch({"spec": {"updateStrategy": {"rollingUpdate": {"partition": 0}}}})

    async def rolled() -> tuple[bool, str]:
        await sts.refresh()
        status = raw(sts).get("status", {})
        done = status.get("updatedReplicas") == replicas and status.get("readyReplicas") == replicas
        return done and status.get("currentRevision") == status.get("updateRevision"), json.dumps(status)

    await until("the rollout of the new settings", rolled, 600, cp)
    for index in range(replicas):
        if json.loads(await _config_file(api, f"pynixd-{index}")) != json.loads(new):
            raise AssertionError(f"pynixd-{index} of the new revision does not read the new settings")
    await holder(api, cp)
    await served(cp, nix, store)
    print("[test] revisions: the rollout ended, and every pod reads the new settings")


async def test(vms: Machines) -> None:
    settings = vms.settings
    cp = await bring_up(vms, addons=(KUBE_PROXY, KUBE_DNS))
    api = await cluster(vms)
    run(settings["deploy"], str(kubeconfig_path(vms)), "--yes")
    print("[test] nixkube deployed through kubenixDeploy, two central pods")
    await wait_for_pods(api, cp, PYNIXD)
    nix, store = await central_client(api, cp)

    await check_routing(api, cp, nix, store)
    # A build pod dials the `reverse` port of the same Service: the holder's slice carries every port, not ssh alone.
    await check_central_builds(api, cp, settings)

    async def delete(pod: str) -> None:
        await (await Pod.get(pod, namespace=NAMESPACE, api=api)).delete(grace_period=30)

    # A freeze or a kill waits out the lease's `ttl` plus `grace`; a clean stop releases it, and the standby takes it
    # at once. Without SIGTERM handling in the pod a delete took as long as a kill (24.6 s). After a kill either pod
    # may take the lease: the killed container restarts in about a second and waits for the same expiry.
    await check_freeze(api, cp, nix, store)
    # The new holder's slice routes the build pods it starts back to it.
    await check_central_builds(api, cp, settings)
    await check_node_build(api, cp, settings, "before a takeover")
    await check_node_builder_takeover(api, vms, cp, settings, nix, store)
    await check_takeover(api, cp, nix, store, what="kill", end=lambda pod: kill_container(cp, pod), at_least=KILLED)
    await check_takeover(api, cp, nix, store, what="release", end=delete, within=RELEASE_SECONDS)
    await check_rollout(api, cp, nix, store)
    await check_rollout_keeps_revisions(api, cp, nix, store)
