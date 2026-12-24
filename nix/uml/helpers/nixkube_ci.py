"""What the CI deployment phases share: `ci.py` and `ci_ha.py`."""

import base64
import os
import shlex
import subprocess

import kr8s.asyncio
from kr8s.asyncio.objects import Pod, Secret, Service
from nixkube_uml import NAMESPACE, listed, pod_ready, pod_state, pod_summary, raw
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
