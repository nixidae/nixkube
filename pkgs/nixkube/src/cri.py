# SPDX-License-Identifier: Apache-2.0

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final

import anyio
import grpclib.client
import httpx
import structlog
from kr8s.asyncio.objects import Node

from cri import cri_grpc, cri_pb2

from .constants import CRI_LIST_TIMEOUT_SECONDS, CRI_SOCKET, KUBE_HOST_IP, KUBE_NODE_NAME

logger = structlog.get_logger("nixkube.cri")

TOKEN: Final = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
KUBELET_TIMEOUT_SECONDS: Final = 10.0


@asynccontextmanager
async def cri_channel(cri_socket: Path) -> AsyncIterator[grpclib.client.Channel]:
    """Open a gRPC channel to the CRI socket, closing it on exit."""
    channel = grpclib.client.Channel(path=str(cri_socket))
    try:
        yield channel
    finally:
        channel.close()


async def runtime_endpoint(client: httpx.AsyncClient, token: str) -> str:
    """The kubelet's own `containerRuntimeEndpoint`, from its `/configz`.

    From the kubelet, not through the API server's node proxy: that asks for `nodes/proxy`, and the kubelet takes
    `nodes/proxy` for a command in any pod. Raises RuntimeError without an answer.
    """
    try:
        response = await client.get("/configz", headers={"Authorization": f"Bearer {token}"})
        response.raise_for_status()
        endpoint = response.json()["kubeletconfig"]["containerRuntimeEndpoint"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        raise RuntimeError(
            f"the kubelet at {client.base_url} did not say where the container runtime listens ({error!r});"
            " nixkube.node.criSocket names it"
        ) from error
    if not isinstance(endpoint, str) or not endpoint:
        raise RuntimeError("the kubelet names no containerRuntimeEndpoint; nixkube.node.criSocket names it")
    return endpoint


async def get_cri_socket() -> Path:
    """The CRI socket's path on the node: `nixkube.node.criSocket`, or what the kubelet says it uses.

    Raises RuntimeError when neither names one.
    """
    if CRI_SOCKET:
        return Path(CRI_SOCKET.removeprefix("unix://"))
    if not KUBE_HOST_IP:
        raise RuntimeError("KUBE_HOST_IP environment variable not set")
    node = await Node.get(KUBE_NODE_NAME)
    port = node.raw["status"]["daemonEndpoints"]["kubeletEndpoint"]["Port"]
    host = f"[{KUBE_HOST_IP}]" if ":" in KUBE_HOST_IP else KUBE_HOST_IP
    # Unverified: a kubelet's serving certificate is self-signed by default. The address is the pod's own node.
    async with httpx.AsyncClient(
        base_url=f"https://{host}:{port}", verify=False, timeout=KUBELET_TIMEOUT_SECONDS, trust_env=False
    ) as client:
        endpoint = await runtime_endpoint(client, (await anyio.Path(TOKEN).read_text()).strip())
    socket = Path(endpoint.removeprefix("unix://"))
    logger.info("cri_socket_discovered", socket=str(socket))
    return socket


async def list_container_ids(cri_socket: Path) -> set[str]:
    """
    List all container IDs from the container runtime via CRI API.

    Connects to the CRI socket and calls RuntimeService.ListContainers()
    to get all containers (running or stopped).

    Args:
        cri_socket: Path to the CRI socket (e.g., Path("/var/run/containerd/containerd.sock"))

    Returns:
        Set of container IDs as strings.

    Raises:
        RuntimeError if unable to connect to CRI, query containers, or if the
        runtime does not answer inside CRI_LIST_TIMEOUT_SECONDS.
    """
    try:
        with anyio.move_on_after(CRI_LIST_TIMEOUT_SECONDS):
            async with cri_channel(cri_socket) as channel:
                stub = cri_grpc.RuntimeServiceStub(channel)
                request = cri_pb2.ListContainersRequest()
                response = await stub.ListContainers(request)
                return {container.id for container in response.containers}
    except Exception as e:
        raise RuntimeError(f"Failed to list containers from CRI socket {cri_socket}: {e}") from e

    # The only way past that block without returning is the deadline.
    raise RuntimeError(f"CRI socket {cri_socket} did not answer ListContainers within {CRI_LIST_TIMEOUT_SECONDS}s")
