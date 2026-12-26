"""The kind jobs, on a guest.

Deploy nixkube with the same `kubenixDeploy` CI runs, deploy the test
workloads with the same one, wait for the jobs, then delete them and check
the CSI cleanup -- the steps of `test-kind-cache` and `test-kind-nocache`,
in order.

kluctl runs here, on the host, against the guest's API server through a
passt forward. That is where kind runs it too: on the runner, not inside a
node. It also keeps `kubenixCI1`'s `cachix push` pre-deploy step working,
because the token is in the host's environment and not the guest's.

Outside the build sandbox only -- the node pulls from registry.k8s.io and
what it deploys comes from ghcr.io:

    nix run --file . internal.ciTest.driver -- --out ./o
"""

import base64
import contextlib
import hashlib
import json
import os
import shlex
import time
from datetime import UTC, datetime

import anyio
import kr8s.asyncio
from kr8s.asyncio.objects import (
    ConfigMap,
    DaemonSet,
    Event,
    Job,
    Namespace,
    Node,
    PersistentVolumeClaim,
    Pod,
    PodTemplate,
    Secret,
    StatefulSet,
)
from nixkube_ci import central_client, check_central_builds, run, wait_for_pods
from nixkube_uml import (
    NAMESPACE,
    Manifest,
    cluster,
    delete,
    listed,
    logs,
    pod_state,
    pod_summary,
    raw,
)
from src.event_reason import EventReason
from vivarium_k8s import KUBE_DNS, KUBE_PROXY, bring_up, kubeconfig_path, until
from vivarium_runner import Machine, MachineError, Machines


async def check_store_split(api: kr8s.asyncio.Api, cp: Machine, nixos: bool) -> None:
    """With `nixkube.hostStore.enable`, the node's OS picks its DaemonSet."""
    node = raw(await Node.get("cp", api=api))
    label = node["metadata"].get("labels", {}).get("nixkube/host")
    assert label == ("nixos" if nixos else None), (
        f"the node's nixkube/host label is {label!r} on a {'NixOS' if nixos else 'non-NixOS'} node"
    )
    serving = "nix-node-host" if nixos else "nix-node-separate"
    idle = "nix-node-separate" if nixos else "nix-node-host"

    # Waited for, not read once: the node moves only after the other
    # DaemonSet's pod has relabelled it, so `rollout status` can pass while
    # the serving pod is seconds old. Measured: 0.4 s, and the check failed.
    async def settled() -> tuple[bool, list[str]]:
        seen = []
        for name, want in ((serving, 1), (idle, 0)):
            status = raw(await DaemonSet.get(name, namespace=NAMESPACE, api=api))["status"]
            ready = status.get("numberReady", 0)
            scheduled = status.get("desiredNumberScheduled", 0)
            seen.append(f"{name} has {ready} ready of {scheduled} scheduled, not {want}")
            if (ready, scheduled) != (want, want):
                return False, seen
        return True, seen

    await until(f"{serving} to serve the node", settled, 300, cp)
    print(f"[test] {serving} serves the node, {idle} schedules nothing")
    if nixos:
        # ./ci.nix leaves the guest's own daemon no substituters, so every
        # path the workloads get comes through nixkube's own daemon.
        nix = "nix --extra-experimental-features nix-command"
        subs = (await cp.succeed(f"{nix} config show substituters")).stdout.strip()
        assert not subs, f"the guest's daemon substitutes from {subs!r}, which hides who fetched"
        own = "/nix/var/nixkube/daemon-socket/socket"
        await cp.succeed(f"test -S {own} && {nix} store info --store unix://{own}")
        print(f"[test] the guest's daemon substitutes from nowhere; nixkube's serves {own}")


def log_events(text: str) -> list[dict[str, object]]:
    """The structured events in a container's log. nixkube and pynixd both
    write one JSON object per line; anything else is not an event."""
    events = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


async def check_store_server(api: kr8s.asyncio.Api, server: str) -> None:
    """The server `nixkube.node.storeServer` names is the one that answers.

    Two witnesses. nixkube's supervisor logs the server it started. pynixd
    itself answers its own operation (`PynixdState`) on the node's socket,
    which a Nix daemon refuses.
    """
    pods = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"})
    serving = [p for p in pods if pod_state(raw(p)) == "Running"]
    assert len(serving) == 1, f"one node pod should serve the node: {pod_summary(pods)}"
    pod = serving[0]
    events = log_events(await logs(pod, container="nix-node"))
    started = {str(e.get("server")) for e in events if e.get("event") == "store_server_starting"}
    assert started == {server}, f"{pod.name} started {sorted(started) or 'no store server'}, not {server}"

    if server != "nix-daemon":
        env = {
            e["name"]: e.get("value")
            for c in raw(pod)["spec"]["containers"]
            if c["name"] == "nix-node"
            for e in c.get("env", [])
        }
        socket = env["PYNIXD_UNIX_PATH"]
        done = await pod.exec(
            ["pynixd", "state", "--section", "stores", "--json", "--socket", socket],
            container="nix-node",
        )
        state = json.loads(done.stdout.decode())
        stores = state.get("stores")
        local = stores.get("local") if isinstance(stores, dict) else None
        assert isinstance(local, dict) and local.get("healthy"), (
            f"pynixd on {socket} has no healthy local store: {stores}"
        )
    print(f"[test] {server} serves the node's store, in {pod.name}")


async def check_sandbox(api: kr8s.asyncio.Api) -> None:
    """A tenant expression's builder sees the sandbox's `/etc/passwd` and nothing of the node container."""
    [pod] = [
        p
        for p in await listed(Pod, api, namespace=NAMESPACE, label_selector={"job-name": "sandbox-probe"})
        if raw(p)["status"].get("phase") == "Succeeded"
    ]
    said = [line.split(" ", 1) for line in (await logs(pod)).splitlines() if line]
    saw = [path for verdict, path in said if verdict == "saw"]
    missed = [path for verdict, path in said if verdict == "missed"]
    assert missed, f"the probe tested no path: {said}"
    assert saw == ["/etc/passwd"], f"a build on the node saw {saw}, and missed {missed}"
    print(f"[test] a build on the node saw {saw}, and missed {missed}")


async def check_fence(api: kr8s.asyncio.Api) -> None:
    """The expression that reads a node key is refused for that read, not for an unrelated failure."""
    notes = [
        str(raw(e).get("message"))
        for e in await listed(Event, api, namespace=NAMESPACE)
        if raw(e)["involvedObject"].get("name", "").startswith("secret-expr-hello-")
    ]
    refused = [note for note in notes if "/etc/nix-key/nix_ed25519" in note and "restricted mode" in note]
    assert refused, "no event says that the fence refused the read:\n" + "\n".join(notes)
    print("[test] the fence refused the read of a node key")


# `nixkube.nodeBuilds`: what a node runs, and what one namespace of it runs.
NODE_BUILDS, NAMESPACE_BUILDS = 8, 4
CROWD = "one of a crowd"
# Evaluates for minutes and builds nothing. The number makes each one another expression.
SLOW_EXPR = f"""# {CROWD}
builtins.foldl' (sum: outer: builtins.foldl' (a: b: a + b) (sum + outer) (builtins.genList (x: x) 100000))
  %d (builtins.genList (x: x) 1000000)
"""
TURN = "this expression had its turn"


async def expr_pod(api: kr8s.asyncio.Api, namespace: str, name: str, expression: str) -> Pod:
    """A pod whose one volume is *expression*. It never starts: its mount is what the check reads."""
    return await volume_pod(api, namespace, name, {"nixExpr": expression})


async def volume_pod(api: kr8s.asyncio.Api, namespace: str, name: str, attributes: dict[str, str]) -> Pod:
    pod: Pod = await Pod(
        {
            "metadata": {"name": name, "namespace": namespace},
            "spec": {
                "restartPolicy": "Never",
                "terminationGracePeriodSeconds": 0,
                "containers": [
                    {
                        "name": "none",
                        "image": "ghcr.io/nixidae/nixkube/scratch:1.0.2",
                        "command": ["none"],
                        "volumeMounts": [{"name": "nix", "mountPath": "/nix", "subPath": "nix"}],
                    }
                ],
                "volumes": [{"name": "nix", "csi": {"driver": "nixkube", "volumeAttributes": attributes}}],
            },
        },
        api=api,
    )
    await pod.create()
    return pod


async def mount_notes(api: kr8s.asyncio.Api, namespace: str) -> str:
    return "\n".join(str(raw(e).get("message")) for e in await listed(Event, api, namespace=namespace))


async def evaluators(cp: Machine, marker: str) -> int:
    """How many evaluators on the node run an expression that holds *marker*.

    By the expression, because every evaluator has the same command: the kubelet mounts a failed volume again after
    0.5 s, so the namespace beside the crowd has an evaluator too.
    """
    found = 0
    for process in await cp.processes():
        for word in process["cmdline"].split():
            if word.endswith("/expr.nix"):
                # Gone since the list was read: not one that runs.
                with contextlib.suppress(MachineError):
                    found += marker in await cp.files.read_text(f"/proc/{process['pid']}/root{word}")
    return found


async def check_build_share(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """A namespace that asks for more expression builds than a node runs does not hold another one's back.

    The crowd's pods evaluate for minutes. The other namespace's expression only throws, and that error in its
    pod's event says that it had a turn. nixidae/security#66.
    """
    crowd, other = "build-crowd", "build-other"
    for name in (crowd, other):
        await Namespace({"metadata": {"name": name}}, api=api).create()
    pods = [await expr_pod(api, crowd, f"slow-{n}", SLOW_EXPR % n) for n in range(NODE_BUILDS + 2)]
    try:

        async def full() -> tuple[bool, str]:
            running = await evaluators(cp, CROWD)
            return running >= NAMESPACE_BUILDS, f"{running} evaluators of the crowd run"

        await until("the crowd's builds run", full, 60, cp)
        started = time.monotonic()
        pods.append(await expr_pod(api, other, "quick", f'throw "{TURN}"'))

        async def served() -> tuple[bool, str]:
            return TURN in await mount_notes(api, other), await mount_notes(api, other)

        await until("another namespace's build has a turn", served, 45, cp)
        print(f"[test] another namespace had its turn after {time.monotonic() - started:.1f} s")
        running, others = await evaluators(cp, CROWD), await evaluators(cp, TURN)
        print(f"[test] the crowd runs {running} evaluators, and the other namespace {others}")
        assert running == NAMESPACE_BUILDS, f"the crowd runs {running} evaluators, and its share is {NAMESPACE_BUILDS}"

        async def told() -> tuple[bool, str]:
            notes = await mount_notes(api, crowd)
            return f"namespace {crowd} is at its {NAMESPACE_BUILDS}-build limit" in notes, notes

        await until("the crowd's own queue says which limit it met", told, 120, cp)
        print("[test] a build past its namespace's share says so in the pod's event")
    finally:
        for pod in pods:
            await delete(pod, cp)


# Where the node pod sees it, as it sees an emptyDir of any pod.
NODE_FLAKE = "/var/lib/kubelet/vivarium-flake"
FLAKE_THAT_READS_A_KEY = """{
  inputs.key = { url = "path:/etc/nix-key"; flake = false; };
  outputs = { key, ... }: {
    packages.x86_64-linux.default = derivation {
      name = "holds-a-key";
      system = "x86_64-linux";
      builder = "/bin/sh";
      args = [ "-c" "read line < ${key}/nix_ed25519; echo $line > $out" ];
    };
  };
}
"""


async def check_flake_fence(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """A `flakeRef` that names a directory of the node is refused, and no node key reaches the store.

    Its flake has the node's signing key as an input. nixidae/security#82.
    """
    namespace = "flake-fence"
    await Namespace({"metadata": {"name": namespace}}, api=api).create()
    await cp.files.write_text(f"{NODE_FLAKE}/flake.nix", FLAKE_THAT_READS_A_KEY)
    pod = await volume_pod(api, namespace, "reads-a-key", {"flakeRef": f"path:{NODE_FLAKE}#default"})
    try:

        async def answered() -> tuple[bool, str]:
            notes = await mount_notes(api, namespace)
            return any(word in notes for word in ("is refused", "Mounted Nix volume", "SetUp failed")), notes

        await until("the node answers for the flake", answered, 120, cp)
        notes = await mount_notes(api, namespace)
        assert f"flake reference 'path:{NODE_FLAKE}#default' is refused" in notes, f"the node took the flake:\n{notes}"
        locked = await cp.files.exists(f"{NODE_FLAKE}/flake.lock")
        assert not locked, "Nix wrote a lock file into the directory of the node"
        print("[test] a flake in a directory of the node was refused")
    finally:
        await delete(pod, cp)


# What the account of a pod that builds for a tenant must not hold: the verbs, then the resource.
FORBIDDEN = (
    (("get", "list", "create", "update", "patch", "delete"), "secrets", ""),
    (("create", "update", "patch", "delete"), "configmaps", ""),
    (("create", "update", "patch", "delete"), "pods", ""),
    (("create", "get"), "pods", "exec"),
    (("create",), "serviceaccounts", "token"),
    # The kubelet takes either verb for a command in any pod of the node.
    (("get", "create"), "nodes", "proxy"),
)


async def allowed(api: kr8s.asyncio.Api, account: str, verb: str, resource: str, sub: str, group: str = "") -> bool:
    """Whether the API server lets *account* of nixkube's namespace do this there."""
    attributes = {"namespace": NAMESPACE, "verb": verb, "resource": resource, "subresource": sub, "group": group}
    review = {
        "apiVersion": "authorization.k8s.io/v1",
        "kind": "SubjectAccessReview",
        "spec": {
            "user": f"system:serviceaccount:{NAMESPACE}:{account}",
            "groups": ["system:serviceaccounts", f"system:serviceaccounts:{NAMESPACE}", "system:authenticated"],
            "resourceAttributes": attributes,
        },
    }
    async with api.call_api(
        "POST", version="authorization.k8s.io/v1", url="subjectaccessreviews", json=review
    ) as response:
        return bool(response.json()["status"]["allowed"])


async def check_accounts(api: kr8s.asyncio.Api) -> None:
    """A pod that builds for a tenant holds no token, or one that can neither read nor change what the cluster
    trusts. The pods: each node DaemonSet's, and the builder Jobs' template."""
    specs = {
        f"DaemonSet/{d.name}": raw(d)["spec"]["template"]["spec"]
        for d in await listed(
            DaemonSet, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"}
        )
    } | {
        f"PodTemplate/{t.name}": raw(t)["template"]["spec"]
        for t in await listed(PodTemplate, api, namespace=NAMESPACE)
        if t.name == "nixkube-builder"
    }
    assert specs, "no pod that builds for a tenant"
    # The control: the account that makes the secrets can, so a review that always says no fails here.
    assert await allowed(api, "nixkube", "create", "secrets", ""), "the review denies what the init Job does"
    held = []
    for name, spec in specs.items():
        if spec.get("automountServiceAccountToken") is False:
            continue
        account = spec.get("serviceAccountName", "default")
        held += [
            f"{name} ({account}): {verb} {'/'.join(filter(None, (resource, sub)))}"
            for verbs, resource, sub in FORBIDDEN
            for verb in verbs
            if await allowed(api, account, verb, resource, sub)
        ]
        # A Job starts a pod with any account of the namespace.
        if await allowed(api, account, "create", "jobs", "", group="batch"):
            held.append(f"{name} ({account}): create jobs")
    assert not held, "a pod that builds for a tenant holds:\n" + "\n".join(held)
    print(f"[test] {', '.join(sorted(specs))} hold no power over the cluster's trust")


OTHER_NODE = "another-node"


KEYS_LABEL = "nixkube.nixidae.org/keys"
INIT_PODS = {"app.kubernetes.io/component": "init"}
# `src/init_keys.py`. A container that does not start ends with another code.
REFUSED = 3
KEY_OBJECTS = ((Secret, "ssh-key"), (ConfigMap, "ssh-dynauth"), (Secret, "nix-key"))


async def key_objects(api: kr8s.asyncio.Api) -> dict[str, Manifest]:
    """What the init Job makes: the content of each object, by its name."""
    found = [await kind.get(name, namespace=NAMESPACE, api=api) for kind, name in KEY_OBJECTS]
    return {o.name: raw(o)["data"] for o in found}


async def check_foreign_keys(api: kr8s.asyncio.Api, cp: Machine, deploy: str, kubeconfig: str) -> None:
    """A deployment does not take a key Secret that has no label of ours, and the command it prints adopts it.

    nixidae/security#35.
    """
    before = await key_objects(api)
    secret = await Secret.get("nix-key", namespace=NAMESPACE, api=api)
    await secret.patch({"metadata": {"labels": {KEYS_LABEL: None}}})
    run(deploy, kubeconfig, "--yes")

    said: list[str] = []

    async def refused() -> tuple[bool, str]:
        pods = await listed(Pod, api, namespace=NAMESPACE, label_selector=INIT_PODS)
        ended = [container_status(raw(p), "init").get("state", {}).get("terminated", {}) for p in pods]
        said.extend(e.get("message", "") for e in ended if e.get("exitCode") == REFUSED)
        return bool(said), f"init pods {pod_summary(pods)}: {ended}"

    await until("the init Job refuses a Secret it did not make", refused, 90, cp)
    job = await Job.get("init", namespace=NAMESPACE, api=api)

    async def failed() -> tuple[bool, str]:
        await job.refresh()
        conditions = raw(job).get("status", {}).get("conditions", [])
        return any(c["type"] == "Failed" and c["status"] == "True" for c in conditions), str(conditions)

    await until("the init Job to end", failed, 60, cp)
    assert await key_objects(api) == before, "the init Job refused a Secret, and changed the keys"
    # The kubelet keeps the end of a long log only, and the commands are there.
    adopt = [line.strip() for line in said[0].splitlines() if line.strip().startswith("kubectl") and " label " in line]
    assert len(adopt) == 1 and "secret/nix-key" in adopt[0] and "ssh-key" not in adopt[0], said[0]
    print(f"[test] the init Job refused an unlabelled Secret, and said: {adopt[0]}")

    await cp.succeed(f"KUBECONFIG=/etc/kubernetes/admin.conf {adopt[0]}")
    run(deploy, kubeconfig, "--yes")

    uid = raw(job)["metadata"]["uid"]

    async def accepted() -> tuple[bool, str]:
        jobs = [j for j in await listed(Job, api, namespace=NAMESPACE) if j.name == "init"]
        # kluctl may delete a Job that succeeded.
        done = all(raw(j)["metadata"]["uid"] != uid and raw(j).get("status", {}).get("succeeded") for j in jobs)
        return done, str([raw(j).get("status") for j in jobs])

    await until("the init Job takes the labelled Secret", accepted, 90, cp)
    assert await key_objects(api) == before, "the init Job changed keys that carry its label"
    print("[test] with the label, the next deployment kept every key")


async def check_own_node(api: kr8s.asyncio.Api) -> None:
    """The node pod's token changes the pod's own Node, and no other."""
    pods = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"})
    [pod] = [p for p in pods if pod_state(raw(p)) == "Running"]
    # The taint keeps every pod of the deployment off it.
    taint = {"key": "nixkube-test/absent", "effect": "NoSchedule"}
    other = Node(
        {"apiVersion": "v1", "kind": "Node", "metadata": {"name": OTHER_NODE}, "spec": {"taints": [taint]}}, api=api
    )

    async def patched(name: str) -> str:
        curl = (
            "d=/var/run/secrets/kubernetes.io/serviceaccount; curl -s --cacert $d/ca.crt"
            ' -H "Authorization: Bearer $(cat $d/token)" -H "Content-Type: application/merge-patch+json"'
            """ -X PATCH -d '{"metadata":{"annotations":{"nixkube-test/patched":"yes"}}}'"""
            f" https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT/api/v1/nodes/{name}"
        )
        return (await pod.exec(["sh", "-c", curl], container="nix-node")).stdout.decode()

    own = raw(pod)["spec"]["nodeName"]
    await other.create()
    try:
        assert json.loads(await patched(own))["kind"] == "Node", f"the node pod cannot change {own}"
        answer = json.loads(await patched(OTHER_NODE))
        assert answer["kind"] == "Status" and answer["code"] in (403, 422), f"it changed {OTHER_NODE}: {answer}"
        assert "its own node alone" in answer["message"], answer
    finally:
        await other.delete()
    print(f"[test] the token of {pod.name} changes {own}, and not {OTHER_NODE}")


async def check_hook_sockets(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """Only root reaches the sockets the NRI hook reports through. The NRI jobs show that the hook does."""
    pods = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"})
    [pod] = [p for p in pods if pod_state(raw(p)) == "Running"]
    spec = raw(pod)["spec"]
    [volume] = [
        m["name"]
        for c in spec["containers"]
        if c["name"] == "nix-node"
        for m in c["volumeMounts"]
        if m["mountPath"] == "/nix"
    ]
    [root] = [v["hostPath"]["path"] for v in spec["volumes"] if v["name"] == volume]
    found = await cp.succeed(f"find {root}/var/nixkube -maxdepth 2 -type s -name 'wait-*.sock'")
    sockets = found.stdout.split()
    assert len(sockets) == 2, f"expected the hook's two sockets, found {sockets}"
    for socket in sockets:
        await cp.fail(f"setpriv --reuid 65534 --regid 65534 --clear-groups test -e {socket}")
    print(f"[test] only root reaches {', '.join(sockets)}")


async def check_copied_to_pynixd(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """The node copies what it mounted to pynixd, over `ssh-ng` from inside its pod.

    The copy runs in the background after a publish, so the witness is the
    node's own counter. A path already in pynixd is skipped, and pynixd keeps
    the signatures it had: a check on pynixd's copy of a path cannot tell a
    node's copy from pynixd's own substitution.
    """
    pods = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"})
    [pod] = [p for p in pods if pod_state(raw(p)) == "Running"]
    port = next(
        e.get("value")
        for c in raw(pod)["spec"]["containers"]
        if c["name"] == "nix-node"
        for e in c.get("env", [])
        if e["name"] == "METRICS_PORT"
    )

    async def copied() -> tuple[bool, str]:
        done = await pod.exec(
            ["sh", "-c", f"curl -s http://127.0.0.1:{port}/metrics | grep '^nixkube_cache_cop'"],
            container="nix-node",
            check=False,
        )
        lines = done.stdout.decode()
        ok = [line for line in lines.splitlines() if line.startswith('nixkube_cache_copies_total{result="ok"}')]
        return bool(ok) and float(ok[0].split()[-1]) > 0, lines or "(no copy metrics yet)"

    await until("a copy the node made to pynixd", copied, 300, cp)
    print(f"[test] {pod.name} copied to pynixd")


PLANNER_LENGTH = 200
"""Derivations in each planner's chain: the size of a small npm graph."""
PLANNERS = 4
"""Planners at once on the builder Jobs."""


def planner_chain(name: str, busybox: str) -> str:
    """A chain of *PLANNER_LENGTH* derivations, each naming the one before.

    No `${`: the text sits in a string of the outer expression, which would interpolate it.
    """
    return (
        f'let b = builtins.storePath "{busybox}"; step = prev: i: derivation {{'
        f' name = "{name}-" + toString i; system = builtins.currentSystem;'
        ' builder = b + "/bin/sh"; args = [ "-c" ("echo " + toString i + " > $out") ];'
        ' prev = if prev == null then "" else prev; };'
        f" in builtins.foldl' step null (builtins.genList (i: i + 1) {PLANNER_LENGTH})"
    )


async def check_builder_job_planners(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest) -> None:
    """Planners on the builder Jobs: each writes a chain of derivations through recursive Nix, at once.

    sg1's pydd planners run there, and one failed with "path '...drv' is not valid" for a derivation it had added
    (2026-12-20, nixidae/nixidae#1967). Only a builder Job offers the feature these builds ask for.
    """
    nix, store = await central_client(api, cp)
    nix_key = await Secret.get("nix-key", namespace=NAMESPACE, api=api)
    signing_key = base64.b64decode(raw(nix_key)["data"]["nix_ed25519"]).decode().strip()
    await cp.succeed(f"install -m 600 /dev/stdin /root/nix-key <<'EOF'\n{signing_key}\nEOF")
    feature = settings["builderJobFeature"]
    tag = time.time_ns()

    async def plan(name: str) -> None:
        script = (
            f"export HOME=$TMPDIR; echo {shlex.quote(planner_chain(name, settings['busybox']))} > e.nix;"
            " d=$(${nix}/bin/nix-instantiate e.nix) || exit 3; echo $d > $out"
        )
        expression = (
            f'let bb = builtins.storePath "{settings["busybox"]}"; nix = builtins.storePath "{settings["nix"]}"; in'
            f' derivation {{ name = "{name}"; system = "{settings["system"]}"; builder = "${{bb}}/bin/sh";'
            f' args = [ "-c" {json.dumps(script)} ];'
            f' requiredSystemFeatures = [ "{feature}" "recursive-nix" ]; }}'
        )
        drv = (await cp.succeed(f"nix-instantiate --expr {shlex.quote(expression)}")).stdout.strip()
        await cp.succeed(f"{nix} copy --no-check-sigs --to {store} {drv}", timeout=300)
        await cp.succeed(f"{nix} store sign --store {store} --key-file /root/nix-key --recursive {drv}")
        out = (
            await cp.succeed(
                f"{nix} build --no-link --print-out-paths --max-jobs 0 --store {store} '{drv}^*'", timeout=900
            )
        ).stdout.strip()
        last = (await cp.succeed(f"{nix} store cat --store {store} {out}")).stdout.strip()
        if not last.endswith(f"-{name}-{PLANNER_LENGTH}.drv"):
            raise AssertionError(f"{name}: the planner's output names {last!r}, not the last derivation of its chain")
        closure = (await cp.succeed(f"{nix} path-info --recursive --store {store} {last}")).stdout.split()
        planned = [path for path in closure if f"-{name}-" in path and path.endswith(".drv")]
        if len(planned) != PLANNER_LENGTH:
            raise AssertionError(f"{name}: central holds {len(planned)} of the {PLANNER_LENGTH} derivations")

    async with anyio.create_task_group() as tg:
        for i in range(PLANNERS):
            tg.start_soon(plan, f"jobplan{tag}-{i}")
    print(f"[test] {PLANNERS} planners at once on the builder Jobs each added a chain of {PLANNER_LENGTH} derivations")


FIXED_TEXT = "fixed\n"
BUILDER_JOB_SHAPES: dict[str, tuple[str, str]] = {
    "fixed-output": (
        'outputHashMode = "flat"; outputHashAlgo = "sha256"; outputHash = "sha256-'
        + base64.b64encode(hashlib.sha256(FIXED_TEXT.encode()).digest()).decode()
        + '"; args = [ "-c" "echo fixed > $out" ];',
        "fixed",
    ),
    # Busybox `sh` reads no `declare`: the builder copies the attributes' JSON file out.
    "structured-attrs": (
        '__structuredAttrs = true; greeting = "hello"; args = [ "-c" \'\'while IFS= read -r l || [ -n "$l" ];'
        ' do printf \'%s\\n\' "$l"; done < "$NIX_ATTRS_JSON_FILE" > ${builtins.placeholder "out"}\'\' ];',
        '"greeting":"hello"',
    ),
}
"""The shapes pynixd's `tests/_conftest/shapes.py` sends its other builder kinds, and text each output holds."""


async def check_builder_job_shapes(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest) -> None:
    """A fixed-output and a structured-attrs build on the builder Jobs, through central (nixidae/nixidae#1967)."""
    nix, store = await central_client(api, cp)
    tag = time.time_ns()
    for shape, (attrs, said) in BUILDER_JOB_SHAPES.items():
        expression = (
            f'let bb = builtins.storePath "{settings["busybox"]}"; in derivation {{ name = "job-{shape}-{tag}";'
            f' system = "{settings["system"]}"; builder = "${{bb}}/bin/sh"; {attrs}'
            f' requiredSystemFeatures = [ "{settings["builderJobFeature"]}" ]; }}'
        )
        drv = (await cp.succeed(f"nix-instantiate --expr {shlex.quote(expression)}")).stdout.strip()
        await cp.succeed(f"{nix} copy --no-check-sigs --to {store} {drv}", timeout=300)
        await cp.succeed(f"{nix} store sign --store {store} --key-file /root/nix-key --recursive {drv}")
        out = (
            await cp.succeed(
                f"{nix} build --no-link --print-out-paths --max-jobs 0 --store {store} '{drv}^*'", timeout=600
            )
        ).stdout.strip()
        text = (await cp.succeed(f"{nix} store cat --store {store} {out}")).stdout
        if said not in text:
            raise AssertionError(f"the builder Job's {shape} output holds {text!r}")
        print(f"[test] a {shape} build ran on a builder Job: {out}")


async def check_central_migration(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest, kubeconfig: str) -> None:
    """sg1's move: a filesystem central built *before*; the redeployed bucket central serves it and builds on a pod.

    The bucket central holds *before* only in its seed, the old store at /data. A node mounts it as sg1's builder
    pods mounted their `cacheEnv` (2026-12-14): its pynixd takes central for a substituter, so it asks whether
    central holds the path, and never asks central to realise it.
    """
    before = await check_central_builds(api, cp, settings)
    selector = {"app.kubernetes.io/component": "pynixd"}
    old = {raw(p)["metadata"]["uid"] for p in await listed(Pod, api, namespace=NAMESPACE, label_selector=selector)}
    run(settings["deployMigration"], kubeconfig, "--yes")
    # The new pod has the old one's name. The deploy may restart it, or not: a changed ConfigMap alone does not.
    for pod in await listed(Pod, api, namespace=NAMESPACE, label_selector=selector):
        if raw(pod)["metadata"]["uid"] in old:
            with contextlib.suppress(kr8s.NotFoundError):
                await pod.delete()

    async def replaced() -> tuple[bool, str]:
        pods = await listed(Pod, api, namespace=NAMESPACE, label_selector=selector)
        return bool(pods) and not old & {raw(p)["metadata"]["uid"] for p in pods}, pod_summary(pods)

    await until("a new pynixd pod", replaced, 300, cp)
    await wait_for_pods(api, cp, selector)
    print("[test] central redeployed as a bucket store")

    template = raw(await Job.get("path-hello", namespace=NAMESPACE, api=api))["spec"]["template"]
    template["metadata"] = {"name": "mount-from-seed", "namespace": NAMESPACE}
    for volume in template["spec"]["volumes"]:
        if "csi" in volume:
            volume["csi"]["volumeAttributes"] = {settings["system"]: before}
    pod = Pod(template, api=api)
    await pod.create()

    # The mount is the answer, not the container: the template runs `hello`, which *before* does not hold.
    async def mounted() -> tuple[bool, str]:
        events = await listed(Event, api, namespace=NAMESPACE, field_selector={"involvedObject.name": pod.name})
        if failed := [e for e in events if raw(e).get("reason") == EventReason.VOLUME_MOUNT_FAILED]:
            raise AssertionError(f"the node cannot mount {before}: {raw(failed[0]).get('message', '')[:600]}")
        said = "; ".join(f"{raw(e)['reason']}: {raw(e).get('message', '')[:300]}" for e in events)
        return any(raw(e).get("reason") == EventReason.VOLUME_MOUNT for e in events), said

    await until(f"a pod that mounts {before}", mounted, 180, cp)
    await delete(pod, cp)
    print(f"[test] a node mounted {before}, which only the old store held")
    await check_central_builds(api, cp, settings)
    await check_boot_from_bucket(api, cp, settings)


async def check_boot_from_bucket(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest) -> None:
    """The bucket alone boots central: plain Nix fetches `cacheEnv` from the init container's own substituters.

    A bucket central keeps no file of a path on disk, so after `ekn deploy` pushes a new `cacheEnv` only the
    bucket holds it. Here `cacheEnv` did not change, so only the seed holds it: a query of central takes it in,
    as the push would write it. Then the init container's image builds it into an empty store, with the bucket as
    its only substituter and no build allowed: what `appstarter init` reads, without the image's own store, which
    holds the same path and would hide a bucket that cannot serve it.
    """
    spec = raw(await StatefulSet.get("pynixd", namespace=NAMESPACE, api=api))["spec"]["template"]["spec"]
    [init] = [c for c in spec["initContainers"] if c["name"] == "appstarter-init"]
    env = {e["name"]: e.get("value") for e in init["env"]}
    wanted = json.loads(env["APPSTARTER_WANTED"])[settings["system"]]
    substituters = env.get("APPSTARTER_SUBSTITUTERS") or ""
    if not substituters:
        raise AssertionError("the bucket central's init container names no substituter of its own")
    nix, store = await central_client(api, cp)
    await cp.succeed(f"{nix} path-info --store {store} {wanted}", timeout=300)
    [central] = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "pynixd"})
    [claim] = [
        v["persistentVolumeClaim"]["claimName"] for v in raw(central)["spec"]["volumes"] if v["name"] == "nix-store"
    ]
    pod = Pod(
        {
            "apiVersion": "v1",
            "kind": "Pod",
            # Exempt from NRI injection, as `appstarter-init` is: injection would fill the store before `nix` runs.
            "metadata": {
                "name": "boot-from-bucket",
                "namespace": NAMESPACE,
                "annotations": {"nixkube/boot-exclude": "true"},
            },
            "spec": {
                "restartPolicy": "Never",
                # The claim is ReadWriteOnce: central's node.
                "nodeName": raw(central)["spec"]["nodeName"],
                "containers": [
                    {
                        "name": "boot",
                        "image": init["image"],
                        "imagePullPolicy": init.get("imagePullPolicy", "IfNotPresent"),
                        "securityContext": {"privileged": True},
                        "command": [
                            settings["appstarterNix"],
                            "--extra-experimental-features",
                            "nix-command",
                            "build",
                            "--store",
                            "/boot",
                            "--substituters",
                            substituters,
                            "--max-jobs",
                            "0",
                            "--option",
                            "sandbox",
                            "false",
                            "--no-link",
                            wanted,
                        ],
                        "volumeMounts": [
                            {"name": "claim", "mountPath": "/data"},
                            {"name": "boot", "mountPath": "/boot"},
                        ],
                    }
                ],
                "volumes": [
                    {"name": "claim", "persistentVolumeClaim": {"claimName": claim}},
                    {"name": "boot", "emptyDir": {}},
                ],
            },
        },
        api=api,
    )
    await pod.create()

    async def booted() -> tuple[bool, str]:
        await pod.refresh()
        phase = raw(pod)["status"].get("phase")
        if phase == "Failed":
            raise AssertionError(f"plain Nix cannot fetch {wanted} from {substituters}:\n{await logs(pod)}")
        return phase == "Succeeded", str(phase)

    await until(f"{wanted} from the bucket alone", booted, 300, cp)
    await delete(pod, cp)
    print(f"[test] plain Nix fetched {wanted} from {substituters} alone")


async def check_store_outage(
    api: kr8s.asyncio.Api, cp: Machine, template: Manifest, nri_template: Manifest | None
) -> None:
    """A store server that does not answer costs the calls made meanwhile, not every call after.

    The socket moves away while its server runs, so each connect fails for
    as long as the test wants. One huggorm store per process refused every
    call after the first failure ("previously failed", nixidae/nixidae#1670).
    An NRI container whose build failed in the outage starts once the store
    is back: sg1's stayed stuck until deleted (nixidae/nixidae#1673).
    """
    pods = await listed(Pod, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"})
    [pod] = [p for p in pods if pod_state(raw(p)) == "Running"]
    env = {
        e["name"]: e.get("value")
        for c in raw(pod)["spec"]["containers"]
        if c["name"] == "nix-node"
        for e in c.get("env", [])
    }
    socket = env.get("PYNIXD_UNIX_PATH") or env.get("NIX_DAEMON_SOCKET_PATH") or "/nix/var/nix/daemon-socket/socket"

    async def sh(command: str) -> str:
        return (await pod.exec(["sh", "-c", command], container="nix-node")).stdout.decode()

    readyz = f"curl -s http://127.0.0.1:{env['READINESS_PORT']}/readyz"
    nri_job = (
        None
        if nri_template is None
        else Job(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": "nri-in-outage", "namespace": NAMESPACE},
                # The failed build ends its pod at once, and the Job's next pod builds again.
                "spec": {"backoffLimit": 3, "template": again(nri_template)},
            },
            api=api,
        )
    )
    await sh(f"mv {socket} {socket}.away")
    try:
        for _ in range(2):
            body = await sh(readyz)
            assert "store: " in body and "cannot connect" in body, f"with the socket away, /readyz said {body!r}"
        if nri_job is not None:
            await nri_job.create()

            async def build_failed() -> tuple[bool, str]:
                events = await listed(Event, api, namespace=NAMESPACE)
                failed = [
                    e
                    for e in events
                    if raw(e).get("reason") == EventReason.BUILD_FAILED
                    and raw(e)["involvedObject"].get("name", "").startswith("nri-in-outage-")
                ]
                return bool(failed), await job_table(api)

            await until("the NRI build in the outage to fail", build_failed, 120, cp)
    finally:
        await sh(f"mv {socket}.away {socket}")

    async def store_answers() -> tuple[bool, str]:
        body = await sh(readyz)
        return "store: " not in body, body

    await until("/readyz to find the store again", store_answers, 60, cp)

    job = Job(
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": "after-outage", "namespace": NAMESPACE},
            "spec": {"backoffLimit": 0, "template": again(template)},
        },
        api=api,
    )
    await job.create()

    async def complete() -> tuple[bool, str]:
        return "after-outage" in await succeeded(api), await job_table(api)

    await until("a publish after the outage", complete, 300, cp)
    await delete(job, cp)
    if nri_job is not None:

        async def nri_complete() -> tuple[bool, str]:
            return "nri-in-outage" in await succeeded(api), await job_table(api)

        await until("the NRI container from the outage to start", nri_complete, 300, cp)
        await delete(nri_job, cp)
    print(f"[test] with {socket} away, /readyz named the store; back, it answered, and a publish mounted")


# A nodeEnv no substituter has, so `appstarter init` seeds the image's copy.
UNFETCHABLE = "/nix/store/" + "0" * 32 + "-nixkube-node-env-unfetchable"

# The livenessProbe's initialDelaySeconds + failureThreshold x periodSeconds in
# kubenix/daemonset.nix, and a period more: a restart would have come by then.
LIVENESS_WINDOW = 30 + 5 * 10 + 10

NODE_PODS = {"app.kubernetes.io/component": "node"}


def wanted_patch(ds: Manifest) -> list[Manifest]:
    """JSON patch ops that point every `APPSTARTER_WANTED` at `UNFETCHABLE`."""
    spec = ds["spec"]["template"]["spec"]
    return [
        {"op": "replace", "path": f"/spec/template/spec/{kind}/{i}/env/{j}/value", "value": UNFETCHABLE}
        for kind in ("initContainers", "containers")
        for i, container in enumerate(spec.get(kind, []))
        for j, env in enumerate(container.get("env", []))
        if env["name"] == "APPSTARTER_WANTED"
    ]


def container_status(pod: Manifest, name: str) -> Manifest:
    statuses = pod.get("status", {}).get("containerStatuses", [])
    return next((s for s in statuses if s["name"] == name), {})


def running_seconds(status: Manifest) -> float:
    started = status.get("state", {}).get("running", {}).get("startedAt")
    if not started:
        return 0.0
    return (datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds()


def asks_unfetchable(pod: Manifest) -> bool:
    return any(
        e.get("value") == UNFETCHABLE
        for c in pod["spec"]["containers"]
        if c["name"] == "nix-node"
        for e in c.get("env", [])
    )


async def check_behind(api: kr8s.asyncio.Api, cp: Machine) -> None:
    """A node that cannot fetch its nodeEnv serves the image's, and is not Ready.

    nixidae/nixidae#1220: such a node reported Ready, so the RollingUpdate
    replaced every node with one that was behind. It must keep running
    (issues #27, #55) and must not restart: liveness stays on the sidecar's
    /healthz, and only readiness reads nixkube's /readyz.
    """
    daemonsets = await listed(DaemonSet, api, namespace=NAMESPACE, label_selector=NODE_PODS)
    for ds in daemonsets:
        ops = wanted_patch(raw(ds))
        assert len(ops) == 2, f"{ds.name}: APPSTARTER_WANTED on appstarter-init and nix-node, found {ops}"
        await ds.patch(ops, type="json")
    print(f"[test] the node DaemonSet asks for {UNFETCHABLE}")

    async def behind_pod() -> tuple[bool, Pod | str]:
        pods = [
            p for p in await listed(Pod, api, namespace=NAMESPACE, label_selector=NODE_PODS) if asks_unfetchable(raw(p))
        ]
        for pod in pods:
            if not running_seconds(container_status(raw(pod), "nix-node")):
                continue
            events = log_events(await logs(pod, container="nix-node"))
            if any(e.get("event") == "node_env_behind" and e.get("wanted") == UNFETCHABLE for e in events):
                return True, pod
        return False, pod_summary(pods) if pods else "(no pod with the new spec yet)"

    pod = await until("a node pod that says it is behind", behind_pod, 300, cp)
    assert isinstance(pod, Pod), pod
    print(f"[test] {pod.name} logged node_env_behind")

    async def window_passed() -> tuple[bool, str]:
        await pod.refresh()
        status = container_status(raw(pod), "nix-node")
        seconds, restarts = running_seconds(status), status.get("restartCount", 0)
        return seconds > LIVENESS_WINDOW or restarts > 0, f"{restarts} restarts"

    await until("the liveness window", window_passed, 300, cp)
    status = container_status(raw(pod), "nix-node")
    assert status.get("restartCount") == 0, f"{pod.name} restarted while behind: {status}"
    assert status.get("ready") is False, f"{pod.name} is behind and reports Ready: {status}"
    assert pod_state(raw(pod)) == "Running", f"{pod.name} stopped serving: {pod_summary([pod])}"

    held = [ds.name for ds in daemonsets if not await ds.rolled_out()]
    assert held, f"the rollout finished onto a node that is behind: {[raw(d).get('status') for d in daemonsets]}"
    print(f"[test] {pod.name} runs, is not Ready, did not restart; {', '.join(held)} held its rollout")


NODE_SOCKET = "/nix/var/nixkube/daemon-socket/socket"
COEXIST = "/tmp/coexist"
NIX = "nix --extra-experimental-features nix-command"

# No lock either writer takes lasts past one SQLite transaction or one path's
# `.lock`. A write that waits this long waits on a lock held for the life of a
# process: the big lock, or `gc.lock`.
WRITE_BOUND = 10.0

COEXIST_JOBS = ("path-hello", "env-ssl")


async def timed(cp: Machine, command: str) -> tuple[str, float]:
    """*command*'s stdout and its wall time in the guest, refused past `WRITE_BOUND`."""
    done = await cp.succeed(
        f"start=$(date +%s%N); out=$(timeout {WRITE_BOUND * 3:.0f} {command}); end=$(date +%s%N);"
        ' echo "$out"; echo $(( (end - start) / 1000000 ))'
    )
    *out, millis = done.stdout.strip().splitlines()
    seconds = int(millis) / 1000
    assert seconds < WRITE_BOUND, f"`{command}` took {seconds:.1f} s, past the {WRITE_BOUND:.0f} s bound"
    return "\n".join(out).strip(), seconds


async def garbage(cp: Machine, name: str) -> str:
    """A new path the host's daemon adds and nothing roots."""
    content = os.urandom(8).hex()
    path, _ = await timed(cp, f'{NIX} eval --store daemon --raw --expr \'builtins.toFile "{name}" "{content}"\'')
    dead = (await cp.succeed(f"nix-store --store daemon --gc --print-dead | grep -c -F {path} || true")).stdout
    assert dead.strip() == "1", f"{path} is not garbage to the host's collector before the test holds it"
    return path


async def hold(cp: Machine, unit: str, path: str) -> None:
    """A client session on the node's socket that holds *path* as a temporary root until `release`.

    `builtins.toFile` of the same name and content is an `AddToStore` of a valid
    path, which the server roots for the session (`local-store.cc:1264`). The
    session stays open while `builtins.exec` waits on a FIFO.
    """
    name = path.split("-", 1)[1]
    content = (await cp.files.read_text(path)).rstrip("\n")
    nix = (await cp.succeed("command -v nix")).stdout.strip()
    await cp.succeed(f"mkfifo {COEXIST}/{unit}.release")
    await cp.succeed(
        f"cat > {COEXIST}/{unit}.nix <<'EOF'\n"
        f'builtins.seq (builtins.toFile "{name}" "{content}")'
        f' (builtins.exec ["/bin/sh" "-c" "read x < {COEXIST}/{unit}.release; echo null"])\n'
        "EOF"
    )
    await cp.succeed(
        f"systemd-run --unit={unit} --collect --property=StandardOutput=file:{COEXIST}/{unit}.log"
        f" --property=StandardError=file:{COEXIST}/{unit}.log"
        f" {nix} --extra-experimental-features nix-command eval --store unix://{NODE_SOCKET} --impure"
        f" --option allow-unsafe-native-code-during-evaluation true --file {COEXIST}/{unit}.nix"
    )
    # The roots file of the node's server, not the socket's answer: a server writes the file after the
    # collector took the root (`gc.cc:139`), so a root in a file is a root the collector has.
    # A file whose lock nobody holds is stale: the daemon worker that added the path left it.
    await cp.wait_until_succeeds(
        f'for f in /nix/var/nix/temproots/*; do grep -q -a -F {path} "$f" && ! flock -n "$f" true && exit 0; done; exit 1',
        timeout=30,
        poll=0.2,
    )


async def release(cp: Machine, unit: str) -> None:
    await cp.succeed(f"timeout 10 sh -c 'echo go > {COEXIST}/{unit}.release'")
    await cp.wait_until_fails(f"systemctl is-active --quiet {unit}", timeout=30)
    log = (await cp.files.read_text(f"{COEXIST}/{unit}.log")).rstrip("\n")
    assert log.strip() == "null", f"the session that held a root ended with:\n{log}"


async def valid_to_both(cp: Machine, path: str, valid: bool) -> None:
    """Whether the host's daemon and the node's server each call *path* valid, asked at once."""
    for store in ("daemon", f"unix://{NODE_SOCKET}"):
        rc = (await cp.execute(f"{NIX} path-info --store {store} {path} >/dev/null 2>&1")).returncode
        assert (rc == 0) == valid, f"{store} calls {path} {'invalid' if valid else 'valid'}"
        rc = (await cp.execute(f"nix-store --store {store} --check-validity {path}")).returncode
        assert (rc == 0) == valid, f"{store} --check-validity calls {path} {'invalid' if valid else 'valid'}"
    on_disk = await cp.files.exists(path)
    assert on_disk == valid, f"{path} {'is not' if valid else 'is still'} on disk"


async def check_writers(cp: Machine) -> None:
    """Each store writer writes while the other runs, and each sees the other's path at once."""
    content = os.urandom(8).hex()
    await cp.succeed(f"echo {content} > {COEXIST}/by-node")
    node_path, node_s = await timed(cp, f"nix-store --store unix://{NODE_SOCKET} --add {COEXIST}/by-node")
    await valid_to_both(cp, node_path, valid=True)
    print(f"[test] the node's server added {node_path} in {node_s:.2f} s; the host's daemon holds it at once")

    content = os.urandom(8).hex()
    await cp.succeed(f"echo {content} > {COEXIST}/by-host")
    # Asked of the node before the host adds it: an answer it kept would now be wrong.
    expected = (await cp.succeed(f"{NIX} store add --dry-run --store daemon {COEXIST}/by-host")).stdout.strip()
    await cp.fail(f"nix-store --store unix://{NODE_SOCKET} --check-validity {expected}")
    host_path, host_s = await timed(cp, f"nix-store --store daemon --add {COEXIST}/by-host")
    assert host_path == expected, f"the host added {host_path}, and add-file named {expected}"
    await valid_to_both(cp, host_path, valid=True)
    print(f"[test] the host's daemon added {host_path} in {host_s:.2f} s; the node's server holds it at once")


async def check_root_file(cp: Machine) -> None:
    """A root the node's server wrote before a collection starts: the host's collector keeps the path."""
    path = await garbage(cp, "coexist-file")
    await hold(cp, "coexist-hold-file", path)
    await cp.succeed(f"nix-store --store daemon --gc > {COEXIST}/gc-file.log 2>&1")
    await valid_to_both(cp, path, valid=True)
    refused = await cp.fail(f"nix-store --store daemon --delete {path}")
    assert "still alive" in refused.stderr, refused.stderr
    print(f"[test] the host's collector kept {path}, held in the node server's roots file")

    await release(cp, "coexist-hold-file")
    await cp.succeed(f"nix-store --store daemon --delete {path}")
    await valid_to_both(cp, path, valid=False)
    print(f"[test] released, the host's collector deleted {path}, and neither store calls it valid")


async def check_root_socket(cp: Machine) -> None:
    """A root the node's server sends while the host's collector runs, after it read the roots files.

    The collector waits at Nix's own synchronisation point for this,
    `_NIX_TEST_GC_SYNC_2` (`gc.cc:537`), in a `--store local` process: the
    variable reaches no daemon. Waiting there it holds `gc.lock`, so the node's
    server cannot take it shared and must use `gc-socket/socket` (`gc.cc:107`).
    """
    path = await garbage(cp, "coexist-socket")
    nix_store = (await cp.succeed("command -v nix-store")).stdout.strip()
    await cp.succeed(f"mkfifo {COEXIST}/gc-sync {COEXIST}/gc-sync.release")
    await cp.succeed(
        f"systemd-run --unit=coexist-gc --collect --setenv=_NIX_TEST_GC_SYNC_2={COEXIST}/gc-sync"
        f" --property=StandardOutput=file:{COEXIST}/gc-socket.log --property=StandardError=file:{COEXIST}/gc-socket.log"
        f" {nix_store} --store local --gc --debug"
    )
    # The open of a FIFO's write end returns once the collector opened its read end. Shell builtins
    # only: a transient unit's PATH holds nothing on NixOS.
    await cp.succeed(
        "systemd-run --unit=coexist-gc-sync --collect /bin/sh -c"
        f" 'exec 3>{COEXIST}/gc-sync; : > {COEXIST}/gc-waits; read x < {COEXIST}/gc-sync.release'"
    )
    await cp.wait_until_succeeds(f"test -e {COEXIST}/gc-waits", timeout=60, poll=0.2)
    await cp.fail("flock --nonblock --shared /nix/var/nix/gc.lock true")
    await hold(cp, "coexist-hold-socket", path)
    await cp.succeed(f"timeout 10 sh -c 'echo go > {COEXIST}/gc-sync.release'")
    await cp.wait_until_fails("systemctl is-active --quiet coexist-gc", timeout=300)
    gc_log = (await cp.files.read_text(f"{COEXIST}/gc-socket.log")).rstrip("\n")
    assert f"got new GC root '{path}'" in gc_log, f"the collector got no root for {path} over its socket"
    assert f"deleting '{path}'" not in gc_log, f"the collector deleted {path}, which the node's server held"
    await valid_to_both(cp, path, valid=True)
    print(f"[test] the host's collector took {path} over its socket from the node's server, and kept it")

    await release(cp, "coexist-hold-socket")
    await cp.succeed(f"nix-store --store daemon --delete {path}")
    await valid_to_both(cp, path, valid=False)
    print(f"[test] released, the host's collector deleted {path}")


def again(template: Manifest) -> Manifest:
    """A Job's pod template without the labels its controller gave it, for a Job of another name."""
    template = json.loads(json.dumps(template))
    labels = template.get("metadata", {}).get("labels", {})
    for key in [k for k in labels if "controller-uid" in k or k.endswith("job-name")]:
        del labels[key]
    return template


async def check_publish_under_gc(api: kr8s.asyncio.Api, cp: Machine, templates: dict[str, Manifest]) -> None:
    """Pods whose closures the host lacks start while the host's collector runs again and again.

    Each publish substitutes through the node's server, and each collection
    runs beside it. A path the publish needs and holds no root for is a path
    a collection deletes: the publish then fails, and the kubelet reports
    FailedMount before it tries again.
    """
    hello = next(
        str(value)
        for volume in templates["path-hello"]["spec"]["volumes"]
        for value in volume.get("csi", {}).get("volumeAttributes", {}).values()
        if str(value).startswith("/nix/store/")
    )
    # A volume's GC root goes when the driver unpublishes it, seconds after its pod: measured, the first
    # collection after the pods went kept `hello`.
    await cp.wait_until_succeeds(
        f"nix-store --store daemon --gc >> {COEXIST}/gc-before.log 2>&1;"
        f" ! nix-store --store daemon --check-validity {hello} 2>/dev/null",
        timeout=120,
        poll=5,
    )
    print(f"[test] the host's collector deleted {hello}, so the pods' closures come from substitution")

    nix_store = (await cp.succeed("command -v nix-store")).stdout.strip()
    await cp.succeed(
        f"systemd-run --unit=coexist-gc-loop --collect /bin/sh -c"
        f" 'while [ ! -e {COEXIST}/stop ]; do echo run; {nix_store} --store daemon --gc 2>&1; done"
        f" > {COEXIST}/gc-loop.log 2>&1'"
    )
    names = [f"coexist-{name}" for name in templates]
    for name, template in templates.items():
        job = Job(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": f"coexist-{name}", "namespace": NAMESPACE},
                "spec": {"backoffLimit": 0, "template": again(template)},
            },
            api=api,
        )
        await job.create()

    async def complete() -> tuple[bool, str]:
        done = await succeeded(api)
        return all(n in done for n in names), await job_table(api)

    try:
        await until("the jobs to complete under collection", complete, 300, cp)
    finally:
        await cp.files.append_text(f"{COEXIST}/stop", "")
        await cp.wait_until_fails("systemctl is-active --quiet coexist-gc-loop", timeout=300)
    runs = (await cp.succeed(f"grep -c '^run$' {COEXIST}/gc-loop.log")).stdout.strip()
    pods = [p for n in names for p in await listed(Pod, api, namespace=NAMESPACE, label_selector={"job-name": n})]
    ours = {p.name for p in pods}
    failed = [
        f"{raw(e)['involvedObject']['name']}: {raw(e).get('message')}"
        for e in await listed(Event, api, namespace=NAMESPACE, field_selector={"reason": "FailedMount"})
        if raw(e)["involvedObject"]["name"] in ours
    ]
    assert not failed, "a publish failed while the host collected garbage:\n" + "\n".join(failed)
    assert int(runs) > 1, f"the host's collector ran {runs} times while the pods started"
    print(f"[test] {', '.join(names)} completed while the host's collector ran {runs} times, with no FailedMount")
    for name in names:
        await delete(await Job.get(name, namespace=NAMESPACE, api=api), cp)


# Under the kubelet's 120 s for one mount call, so a mount that only its second try ends does not pass.
BUSY_MOUNT = 100


async def check_busy_node(api: kr8s.asyncio.Api, cp: Machine, system: str) -> None:
    """A volume that needs a build mounts while other programs of the node keep every CPU busy."""
    cpus = int((await cp.succeed("nproc")).stdout)
    # A new path, so no image of it is in the store.
    path = await garbage(cp, "busy-node")
    units = [f"busy-node-{n}" for n in range(2 * cpus)]
    pod = None
    try:
        for unit in units:
            await cp.succeed(f"systemd-run --unit={unit} --collect /bin/sh -c 'while :; do :; done'")

        # The kernel's 10 s average. pynixd reads the load over a few seconds, so it has seen it by then.
        async def busy() -> tuple[bool, str]:
            some = (await cp.files.read_text("/proc/pressure/cpu")).splitlines()[0]
            return float(some.split("avg10=")[1].split()[0]) >= 50, some

        await until("the node's CPUs to be busy", busy, 60, cp)
        started = time.monotonic()
        pod = await volume_pod(api, NAMESPACE, "busy-node", {system: path})
        # By uid: the events of an earlier pod of this name outlive it.
        uid = raw(pod)["metadata"]["uid"]

        async def mounted() -> tuple[bool, str]:
            events = [
                raw(e)
                for e in await listed(Event, api, namespace=NAMESPACE)
                if raw(e)["involvedObject"].get("uid") == uid
            ]
            notes = "\n".join(f"{e.get('reason')}: {e.get('message')}" for e in events)
            return any(e.get("reason") == EventReason.VOLUME_MOUNT.value for e in events), notes

        await until("a volume to mount on the busy node", mounted, BUSY_MOUNT, cp)
        _, still = await busy()
        print(
            f"[test] with {len(units)} busy loops on {cpus} CPUs a new volume mounted in"
            f" {time.monotonic() - started:.1f} s; CPU pressure {still}"
        )
    finally:
        await cp.succeed(f"systemctl stop {' '.join(units)}")
        if pod is not None:
            await delete(pod, cp)


async def check_coexistence(api: kr8s.asyncio.Api, cp: Machine, templates: dict[str, Manifest], system: str) -> None:
    """The node's store server and the host's daemon share /nix: locks and temporary roots, both ways."""
    await cp.succeed(f"rm -rf {COEXIST} && mkdir -p {COEXIST}")
    await check_writers(cp)
    await check_root_file(cp)
    await check_root_socket(cp)
    await check_publish_under_gc(api, cp, templates)
    await check_busy_node(api, cp, system)


def node_line(node: Node) -> str:
    conditions = raw(node).get("status", {}).get("conditions", [])
    ready = any(c["type"] == "Ready" and c["status"] == "True" for c in conditions)
    return f"{node.name} {'Ready' if ready else 'NotReady'}"


async def succeeded(api: kr8s.asyncio.Api) -> set[str]:
    return {j.name for j in await listed(Job, api, namespace=NAMESPACE) if raw(j).get("status", {}).get("succeeded")}


async def job_table(api: kr8s.asyncio.Api) -> str:
    return "\n".join(
        f"{j.name} succeeded={raw(j).get('status', {}).get('succeeded', 0)} failed={raw(j).get('status', {}).get('failed', 0)}"
        for j in await listed(Job, api, namespace=NAMESPACE)
    )


async def test(vms: Machines) -> None:
    settings = vms.settings
    cp = await bring_up(vms, addons=(KUBE_PROXY, KUBE_DNS))
    api = await cluster(vms)

    kubeconfig = str(kubeconfig_path(vms))
    print(f"[test] the host reaches the API server on {cp.reachable(6443)[0]}")
    print("\n".join(node_line(n) for n in await listed(Node, api)))

    if settings["foreignHost"]:
        await cp.files.remove("/etc/NIXOS")
        print("[test] /etc/NIXOS removed: the node is not NixOS to nixkube")

    run(settings["deploy"], kubeconfig, "--yes")
    print("[test] nixkube deployed through kubenixDeploy")

    async def node_rolled_out() -> tuple[bool, str]:
        daemonsets = await listed(
            DaemonSet, api, namespace=NAMESPACE, label_selector={"app.kubernetes.io/component": "node"}
        )
        rolled = [await d.rolled_out() for d in daemonsets]
        seen = "; ".join(f"{d.name} {raw(d).get('status', {})}" for d in daemonsets)
        return bool(rolled) and all(rolled), seen or "(no DaemonSet yet)"

    await until("the node DaemonSet", node_rolled_out, 300, cp)
    print("[test] the node DaemonSet rolled out")

    if settings["hostStore"]:
        await check_store_split(api, cp, nixos=not settings["foreignHost"])

    if settings["pynixd"]:
        # pynixd is a StatefulSet whose claim names no StorageClass, so
        # it only runs on a cluster with a default one -- see
        # `services.vivarium-k8s.persistentVolumes` in nix/uml/ci.nix. The
        # claim is reported beside the pod because a Pending pod and an
        # unbound claim look the same from here.
        await wait_for_pods(api, cp, {"app.kubernetes.io/component": "pynixd"})
        claims = ", ".join(
            f"{c.name} {raw(c).get('status', {}).get('phase')} {raw(c)['spec'].get('volumeName')}"
            for c in await listed(PersistentVolumeClaim, api, namespace=NAMESPACE)
        )
        print(f"[test] the pynixd cache is ready, on {claims}")

    run(settings["deployWorkloads"], kubeconfig, "--yes")
    print("[test] the test workloads are deployed")

    asserted = settings["assertedJobs"]

    async def complete() -> tuple[bool, str]:
        done = await succeeded(api)
        missing = [job for job in asserted if job not in done]
        return (
            not missing,
            f"still waiting on {', '.join(missing)}" if missing else "all",
        )

    await until(f"{len(asserted)} jobs to complete", complete, 600, cp)
    print(f"[test] {', '.join(asserted)} all completed")

    # The driver reports each publish on the pod it served. A job can
    # complete with its store from somewhere else, and then there is
    # no such event.
    mounts = await listed(Event, api, namespace=NAMESPACE, field_selector={"reason": EventReason.VOLUME_MOUNT.value})
    assert mounts, "the jobs completed and the CSI driver reported no NixVolumeMount"
    print(f"[test] the CSI driver reported {len(mounts)} NixVolumeMount events")

    await check_sandbox(api)
    await check_fence(api)
    await check_flake_fence(api, cp)
    await check_build_share(api, cp)
    await check_accounts(api)
    await check_foreign_keys(api, cp, settings["deploy"], kubeconfig)
    await check_own_node(api)
    await check_hook_sockets(api, cp)
    await check_store_server(api, settings["storeServer"])
    if settings["pynixd"]:
        await check_copied_to_pynixd(api, cp)
    if settings["deployMigration"]:
        await check_central_migration(api, cp, settings, kubeconfig)
    elif settings["centralBuilds"]:
        await check_central_builds(api, cp, settings)
    if settings["builderJobFeature"]:
        await check_builder_job_planners(api, cp, settings)
        await check_builder_job_shapes(api, cp, settings)

    # And the ones that must not finish -- see ci/test-jobs.nix.
    #
    # Each asks the driver for something that cannot be built, so a
    # success here is a driver that mounted the wrong thing quietly.
    #
    # Asked once, after the others are done, rather than waited for:
    # "has not succeeded" is true of a Job that failed and of one that
    # is still trying, so there is nothing to poll. It can miss a
    # success that arrives later; it cannot report one that never came.
    rejected = settings["rejectedJobs"]
    wrong = sorted(await succeeded(api) & set(rejected))
    assert not wrong, (
        f"{', '.join(wrong)} succeeded, and each of them asks for"
        " something that cannot be built:\n" + await job_table(api)
    )
    print(f"[test] {', '.join(rejected)} were all refused")

    # Two writers on one /nix: the node's server and the NixOS host's daemon.
    coexist = settings["hostStore"] and not settings["foreignHost"]
    templates = {
        name: raw(await Job.get(name, namespace=NAMESPACE, api=api))["spec"]["template"]
        for name in (COEXIST_JOBS if coexist else ())
    }
    outage = raw(await Job.get("path-hello", namespace=NAMESPACE, api=api))["spec"]["template"]
    nri_outage = (
        raw(await Job.get("nri-hello-ro", namespace=NAMESPACE, api=api))["spec"]["template"]
        if "nri-hello-ro" in settings["deployedJobs"]
        else None
    )

    for name in settings["deployedJobs"]:
        await delete(await Job.get(name, namespace=NAMESPACE, api=api), cp)
    selector = f"job-name in ({','.join(settings['deployedJobs'])})"

    async def pods_gone() -> tuple[bool, str]:
        pods = await listed(Pod, api, namespace=NAMESPACE, label_selector=selector)
        return not pods, pod_summary(pods)

    await until("the jobs' pods to go", pods_gone, 120, cp)
    print("[test] the jobs are gone and their pods with them")

    await check_store_outage(api, cp, outage, nri_outage)

    if coexist:
        await check_coexistence(api, cp, templates, settings["system"])

    # What `vivarium.diskSize` has to cover, measured rather than
    # guessed: the images this node pulled, every store path the jobs
    # asked for, and pynixd's volume when there is one. A runner has
    # 14 GB for the whole guest.
    print(
        "[test] node disk\n"
        + (await cp.succeed("df -h /; du -sh /var/lib/vivarium-storage 2>/dev/null || true")).stdout
    )

    # Last: it leaves the node on a nodeEnv the deployment did not ask for.
    await check_behind(api, cp)
