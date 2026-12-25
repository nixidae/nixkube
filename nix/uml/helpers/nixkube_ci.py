"""What the CI deployment phases share: `ci.py` and `ci_ha.py`."""

import base64
import json
import os
import shlex
import subprocess
import time

import kr8s.asyncio
from kr8s.asyncio.objects import Event, Pod, Secret, Service
from nixkube_uml import NAMESPACE, Manifest, listed, pod_ready, pod_state, pod_summary, raw
from vivarium_k8s import until
from vivarium_runner import Machine


def run(script: str, kubeconfig: str, *args: str) -> None:
    """One of CI's deployment scripts, run the way CI runs it."""
    env = dict(os.environ, KUBECONFIG=kubeconfig)
    done = subprocess.run(
        [f"{script}/bin/kubenixDeploy", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(
            f"{script}/bin/kubenixDeploy exited {done.returncode}\n"
            f"--- stdout ---\n{done.stdout[-4000:]}\n"
            f"--- stderr ---\n{done.stderr[-4000:]}"
        )


async def central_client(api: kr8s.asyncio.Api, cp: Machine) -> tuple[str, str]:
    """The `nix-command` CLI on *cp* with `NIX_SSHOPTS` for central, and central's store URI, as the cluster key,
    which `trustClusterKey` trusts."""
    service = await Service.get("pynixd", namespace=NAMESPACE, api=api)
    secret = await Secret.get("ssh-key", namespace=NAMESPACE, api=api)
    key = base64.b64decode(raw(secret)["data"]["id_ed25519"]).decode()
    await cp.succeed(f"install -m 600 /dev/stdin /root/central-key <<'EOF'\n{key}EOF")
    store = shlex.quote(f"ssh-ng://nix@{raw(service)['spec']['clusterIP']}?ssh-key=/root/central-key")
    ssh = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
    return f"NIX_SSHOPTS={shlex.quote(ssh)} nix --extra-experimental-features nix-command", store


async def wait_for_pods(api: kr8s.asyncio.Api, cp: Machine, selector: dict[str, str]) -> None:
    """Every pod the selector matches runs, and is ready."""

    def up(pod: Pod) -> bool:
        ready, total = pod_ready(raw(pod)).split("/")
        return pod_state(raw(pod)) == "Running" and ready == total

    async def ready() -> tuple[bool, str]:
        pods = await listed(Pod, api, namespace=NAMESPACE, label_selector=selector)
        return bool(pods) and all(up(p) for p in pods), pod_summary(pods)

    await until(f"pods {selector}", ready, 300, cp)


async def scheduled(api: kr8s.asyncio.Api) -> list[Event]:
    return await listed(Event, api, namespace=NAMESPACE, field_selector={"reason": "Scheduled"})


async def central_drv(
    api: kr8s.asyncio.Api, cp: Machine, settings: Manifest, *, name: str, script: str, features: list[str]
) -> str:
    """A derivation of *script* in central's store, signed, ready for a client to build there: its `.drv` path."""
    nix, store = await central_client(api, cp)
    nix_key = await Secret.get("nix-key", namespace=NAMESPACE, api=api)
    signing_key = base64.b64decode(raw(nix_key)["data"]["nix_ed25519"]).decode().strip()
    expression = (
        f'let bb = builtins.storePath "{settings["busybox"]}"; in derivation {{'
        f' name = "{name}"; system = "{settings["system"]}"; builder = "${{bb}}/bin/sh";'
        f' args = [ "-c" {json.dumps(script)} ]; PATH = "${{bb}}/bin";'
        f" requiredSystemFeatures = [ {' '.join(json.dumps(f) for f in features)} ]; }}"
    )
    drv = (await cp.succeed(f"nix-instantiate --expr {shlex.quote(expression)}")).stdout.strip()
    # A node substitutes a build pod's inputs from central only if signed by a key it trusts: sg1's deploy signs
    # with one. And a build's own copy asks central to check signatures, so `solid deploy` copies first.
    await cp.succeed(f"install -m 600 /dev/stdin /root/nix-key <<'EOF'\n{signing_key}\nEOF")
    await cp.succeed(f"{nix} copy --no-check-sigs --to {store} {drv}", timeout=300)
    await cp.succeed(f"{nix} store sign --store {store} --key-file /root/nix-key --recursive {drv}")
    return drv


def central_build(nix: str, store: str, drv: str) -> str:
    """The command that builds *drv* through central, with no local build."""
    return f"{nix} build --no-link --print-out-paths --max-jobs 0 --store {store} '{drv}^*'"


async def check_central_builds(api: kr8s.asyncio.Api, cp: Machine, settings: Manifest) -> str:
    """A client builds through central over `ssh-ng`, and central runs the build on a build pod: the output.

    sg1's `solid deploy` builds this way.
    """
    nix, store = await central_client(api, cp)
    drv = await central_drv(
        api,
        cp,
        settings,
        name=f"central-build-{time.time_ns()}",
        script="echo built > $out",
        features=settings["buildPodFeatures"],
    )
    before = {raw(e)["involvedObject"]["name"] for e in await scheduled(api)}
    done = await cp.succeed(central_build(nix, store, drv), timeout=600)
    out = done.stdout.strip()
    print(f"[test] central built {out}")

    # The build pod is gone by now; its `Scheduled` event stays. Central logs `build_pod_farm` only at INFO.
    pods = {raw(e)["involvedObject"]["name"] for e in await scheduled(api)} - before
    assert pods, f"central built {out}, and no pod was scheduled for it"
    print(f"[test] central built {out} on {', '.join(sorted(pods))}")
    return out
