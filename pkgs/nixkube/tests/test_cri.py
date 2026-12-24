# SPDX-License-Identifier: Apache-2.0

"""The CRI query the volume sweep waits on.

Issue #38 gave every nix call in the GC loop a deadline, for one reason:
the loop awaits one step at a time, so a call that never returns ends
collection on that node until the pod restarts. `list_container_ids` is
the same shape on a socket those timeouts never covered, and the NRI
plugin also asks it once before it registers.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import httpx
import pytest

from cri import cri_grpc
from src import cri

SOCKET = Path("/run/containerd/containerd.sock")


@asynccontextmanager
async def _channel(_socket: Path) -> AsyncIterator[object]:
    yield object()


class _Containers:
    def __init__(self, ids: list[str]) -> None:
        self.containers: list[object] = [type("C", (), {"id": i})() for i in ids]


def _stub_with(answer: Callable[[], Awaitable[object]]) -> type:
    class Stub:
        def __init__(self, _channel: object) -> None:
            pass

        async def ListContainers(self, _request: object) -> object:
            return await answer()

    return Stub


@pytest.mark.asyncio
async def test_it_returns_the_runtimes_container_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer() -> _Containers:
        return _Containers(["aaa", "bbb"])

    monkeypatch.setattr(cri, "cri_channel", _channel)
    monkeypatch.setattr(cri_grpc, "RuntimeServiceStub", _stub_with(answer))

    assert await cri.list_container_ids(SOCKET) == {"aaa", "bbb"}


@pytest.mark.asyncio
async def test_a_runtime_that_never_answers_raises_rather_than_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the deadline this call never returns, and the sweep never ends.

    The sweep is detached, so nothing above it notices: volume collection
    on that node simply stops, which is #38 with a different socket.
    """

    async def never() -> None:
        await anyio.sleep_forever()

    monkeypatch.setattr(cri, "cri_channel", _channel)
    monkeypatch.setattr(cri_grpc, "RuntimeServiceStub", _stub_with(never))
    monkeypatch.setattr(cri, "CRI_LIST_TIMEOUT_SECONDS", 0.05)

    with anyio.fail_after(5):
        with pytest.raises(RuntimeError, match="did not answer ListContainers"):
            await cri.list_container_ids(SOCKET)


@pytest.mark.asyncio
async def test_a_socket_error_still_names_the_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse() -> None:
        raise ConnectionRefusedError("no such socket")

    monkeypatch.setattr(cri, "cri_channel", _channel)
    monkeypatch.setattr(cri_grpc, "RuntimeServiceStub", _stub_with(refuse))

    with pytest.raises(RuntimeError, match=str(SOCKET)):
        await cri.list_container_ids(SOCKET)


def _kubelet(answer: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="https://10.0.0.1:10250", transport=httpx.MockTransport(answer))


@pytest.mark.asyncio
async def test_the_kubelet_names_the_runtimes_socket() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert (request.url.path, request.headers["Authorization"]) == ("/configz", "Bearer token")
        return httpx.Response(200, json={"kubeletconfig": {"containerRuntimeEndpoint": "unix:///run/crio/crio.sock"}})

    async with _kubelet(answer) as client:
        assert await cri.runtime_endpoint(client, "token") == "unix:///run/crio/crio.sock"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, text="Forbidden"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"kubeletconfig": {}}),
        httpx.Response(200, json={"kubeletconfig": {"containerRuntimeEndpoint": ""}}),
        httpx.Response(200, json=[]),
    ],
)
async def test_a_kubelet_that_does_not_say_names_the_option(response: httpx.Response) -> None:
    async with _kubelet(lambda _request: response) as client:
        with pytest.raises(RuntimeError, match=r"nixkube\.node\.criSocket"):
            await cri.runtime_endpoint(client, "token")


@pytest.mark.asyncio
async def test_the_option_asks_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cri, "CRI_SOCKET", "unix:///run/k3s/containerd/containerd.sock")
    assert await cri.get_cri_socket() == Path("/run/k3s/containerd/containerd.sock")
