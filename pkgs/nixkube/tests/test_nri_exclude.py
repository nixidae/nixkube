# SPDX-License-Identifier: Apache-2.0
"""`CreateContainer` stands down for a container that asked to be left alone.

`parse_nix_exclude` is tested next door, and a correct parser wired in too
late is the failure this file exists for: the exclusion has to happen *before*
anything reads the container's environment, because reading it is what leads
to `fetch_packages` realising a closure into the node's store.

The case that forced it: `appstarter-init` mounts its store at `/nix-volume`,
so the `/nix` check above it never matches, and its `APPSTARTER_WANTED`
environment named the closure of the very pynixd that would have had to serve
it. nixidae/nixidae#493, nixidae/nixidae#363.
"""

from __future__ import annotations

import pytest
from grpclib.server import Stream
from nri.nri_pb2 import CreateContainerRequest, CreateContainerResponse

from src.nri import server as nri_server


class _Stream(Stream[CreateContainerRequest, CreateContainerResponse]):
    """The two calls `CreateContainer` makes on a grpclib stream.

    `Stream.__init__` needs a live HTTP/2 stream, so it is not called.
    """

    def __init__(self, request: CreateContainerRequest) -> None:
        self._request = request
        self.sent: list[CreateContainerResponse] = []

    async def recv_message(self) -> CreateContainerRequest:
        return self._request

    async def send_message(self, message: CreateContainerResponse) -> None:
        self.sent.append(message)


def _request(annotations: dict[str, str], *, container: str = "appstarter-init") -> CreateContainerRequest:
    request = CreateContainerRequest()
    request.pod.namespace = "nixkube"
    request.pod.name = "pynixd-0"
    request.pod.annotations.update(annotations)
    request.container.name = container
    request.container.id = "c0"
    # containerd sets it on every container; without it the plugin asks the API server.
    request.container.annotations["io.kubernetes.cri.image-name"] = "ghcr.io/nixidae/nixkube/scratch:1.0.2"
    return request


async def _create(monkeypatch: pytest.MonkeyPatch, request: CreateContainerRequest) -> _Stream:
    """Drive `CreateContainer` without a plugin instance.

    The early returns under test read the request and module-level helpers,
    never `self`, so an instance without `__init__` is enough to reach them --
    and a real `NriPlugin` would want a ZeroMQ server and a CRI socket.
    """
    monkeypatch.setattr(nri_server, "get_current_system", lambda: "x86_64-linux")
    stream = _Stream(request)
    plugin = nri_server.NriPlugin.__new__(nri_server.NriPlugin)
    await plugin.CreateContainer(stream)
    return stream


@pytest.mark.asyncio
class TestTheExclusion:
    async def test_an_excluded_container_is_answered_with_an_empty_adjustment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = await _create(monkeypatch, _request({"nixkube/appstarter-init-exclude": "true"}))

        assert len(stream.sent) == 1
        adjustment = stream.sent[0].adjust
        assert not adjustment.mounts
        assert not adjustment.env

    async def test_the_environment_is_never_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The reason the check sits where it does. Extracting the store paths
        is what leads to realising them on the node, and for this container
        the only substituter for that closure is the workload it is starting."""
        called: list[object] = []
        monkeypatch.setattr(
            nri_server,
            "extract_container_store_paths",
            lambda *args: called.append(args) or set(),
        )

        await _create(monkeypatch, _request({"nixkube/appstarter-init-exclude": "true"}))

        assert called == []

    async def test_a_container_nobody_excluded_is_still_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The negative control. Without it a stand-down that fired for every
        container would pass every test above."""
        called: list[object] = []
        monkeypatch.setattr(
            nri_server,
            "extract_container_store_paths",
            lambda *args: called.append(args) or set(),
        )

        await _create(monkeypatch, _request({}, container="pynixd"))

        assert called, "the exclusion fired for a container that asked for nothing"

    @pytest.mark.parametrize(
        "handler",
        [
            "contrast-insecure-metal-qemu-9cc1b810",
            "contrast-cc-metal-qemu-snp-1a2b3c4d",
            "kata-qemu-snp",
            "kata-qemu-coco-dev",
        ],
    )
    async def test_a_confidential_runtime_is_never_read(self, monkeypatch: pytest.MonkeyPatch, handler: str) -> None:
        """A confidential pod's image carries its own store, and the node is
        outside its trust boundary: anything nixkube adds breaks the pod's
        attestation policy. nixidae/nixidae#2041."""
        called: list[object] = []
        monkeypatch.setattr(
            nri_server,
            "extract_container_store_paths",
            lambda *args: called.append(args) or set(),
        )
        request = _request({}, container="nextcloud")
        request.pod.runtime_handler = handler

        stream = await _create(monkeypatch, request)

        assert called == []
        assert len(stream.sent) == 1
        assert not stream.sent[0].adjust.mounts
        assert not stream.sent[0].adjust.args

    async def test_plain_kata_is_still_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The negative control for the runtime stand-down: Kata without a TEE
        gets its /nix over virtio-fs, as before."""
        called: list[object] = []
        monkeypatch.setattr(
            nri_server,
            "extract_container_store_paths",
            lambda *args: called.append(args) or set(),
        )
        request = _request({}, container="pynixd")
        request.pod.runtime_handler = "kata"

        await _create(monkeypatch, request)

        assert called, "the runtime stand-down fired for plain Kata"

    async def test_a_mounted_nix_still_stands_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The check that was there first, and that this one had to be placed
        before: a container carrying its own `/nix` is left alone whatever its
        annotations say."""
        request = _request({})
        request.container.mounts.add(destination="/nix", source="/nix")

        stream = await _create(monkeypatch, request)

        assert len(stream.sent) == 1
        assert not stream.sent[0].adjust.mounts
