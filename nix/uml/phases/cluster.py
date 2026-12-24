"""A kubeadm cluster: the control plane `cp`, which runs the workloads, and `worker`."""

from kr8s.asyncio.objects import Node
from nixkube_uml import cluster
from vivarium_k8s import bring_up
from vivarium_runner import Machines

# The host phase rolls out to `worker`; nothing else runs there. The switch
# Jobs set `nodeName` and tolerate every taint, so this keeps out only what
# the scheduler places.
WORKER_TAINT = "nixkube.nixidae.org/host-only"


async def test(vms: Machines) -> None:
    print(
        f"[nixkube] kubernetes {vms.settings['kubernetesVersion']}, the node's store is the sandbox's",
        flush=True,
    )
    await bring_up(vms, schedulable=True)
    worker = await Node.get("worker", api=await cluster(vms))
    await worker.taint(WORKER_TAINT, effect="NoSchedule")
