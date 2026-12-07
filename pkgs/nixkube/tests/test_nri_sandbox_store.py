# SPDX-License-Identifier: Apache-2.0
"""The build sandbox on the NRI store route (`nri/sandbox.py`): the builder's `/nix` is a pod store of its own, and
the mount worker binds `/bin/sh` and `/bin/launcher` from the node's store (pynixd/docs/design/build-pod-isolation.md).
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from grpclib.exceptions import GRPCError
from grpclib.server import Stream

from nri import nri_pb2
from src.nri import server as nri_server
from src.nri.mount import open_file_beneath
from src.nri.pod_store import CONTAINER_VOLUME_PREFIX
from src.nri.sandbox import (
    LAUNCHER,
    LAUNCHER_ANNOTATION,
    SANDBOX_ANNOTATION,
    SHELL,
    SHELL_ANNOTATION,
    SandboxRequest,
    sandbox_adjustment,
    sandbox_files,
    sandbox_request,
    store_path_of,
)

SH = "/nix/store/00000000000000000000000000000001-busybox/bin/sh"
LAUNCH = "/nix/store/00000000000000000000000000000002-pynixd-launcher/bin/pynixd-launcher"
BUSYBOX = Path("/var/lib/nix-csi/nix/store/x-busybox/bin/busybox")
REQUEST = SandboxRequest("build", network=False, shell=SH, launcher=LAUNCH)


def test_the_request_names_the_launcher() -> None:
    annotations = {SANDBOX_ANNOTATION: "build", SHELL_ANNOTATION: SH, LAUNCHER_ANNOTATION: LAUNCH}
    assert sandbox_request(annotations) == REQUEST


def test_the_worker_binds_the_shell_and_the_launcher() -> None:
    assert sandbox_files(REQUEST) == [(PurePosixPath(SH), SHELL), (PurePosixPath(LAUNCH), LAUNCHER)]
    assert store_path_of(PurePosixPath(LAUNCH)) == PurePosixPath(
        "/nix/store/00000000000000000000000000000002-pynixd-launcher"
    )


@pytest.mark.parametrize("launcher", ["/bin/launcher", "/nix/store", "/nix/store/x/../../etc/shadow", "rel/path"])
def test_a_launcher_outside_the_store_is_refused(launcher: str) -> None:
    with pytest.raises(ValueError, match="not a file in /nix/store"):
        sandbox_files(SandboxRequest("build", network=False, launcher=launcher))


def test_without_a_farm_the_runtime_mounts_nothing_and_the_sandbox_stays() -> None:
    """The store, the shell and the launcher come from the mount worker; the namespaces, the filter and the
    removed kubelet files are the runtime's, as on the CSI route."""
    container = nri_pb2.Container(name="build")
    adjust = sandbox_adjustment(REQUEST, container, machine="x86_64", busybox=BUSYBOX, farm=None)
    assert all(m.destination.startswith("-") for m in adjust.mounts)
    assert {"ipc", "uts", "cgroup", "network"} <= {n.type for n in adjust.linux.namespaces}
    assert adjust.linux.seccomp_policy.syscalls
    assert adjust.hooks.create_container


def test_a_file_destination_is_made_beneath_the_root(tmp_path: Path) -> None:
    descriptor = open_file_beneath(tmp_path, Path("/bin/launcher"))
    os.close(descriptor)
    assert (tmp_path / "bin/launcher").is_file()


@pytest.mark.parametrize("link", ["bin", "bin/launcher"])
def test_a_link_on_the_way_to_a_file_destination_refuses_it(tmp_path: Path, link: str) -> None:
    """The image is the pod author's: a link there must not move a root-made bind out of the container."""
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    (root / "bin").mkdir(parents=True)
    if link == "bin":
        (root / "bin").rmdir()
    (root / link).symlink_to(outside / "x")

    with pytest.raises(OSError):  # noqa: PT011 -- ELOOP or ENOTDIR, by kernel
        os.close(open_file_beneath(root, Path("/bin/launcher")))
    assert not (outside / "x").exists()


class _Stream(Stream[nri_pb2.CreateContainerRequest, nri_pb2.CreateContainerResponse]):
    def __init__(self, request: nri_pb2.CreateContainerRequest) -> None:
        self._request = request
        self.sent: list[nri_pb2.CreateContainerResponse] = []

    async def recv_message(self) -> nri_pb2.CreateContainerRequest:
        return self._request

    async def send_message(self, message: nri_pb2.CreateContainerResponse) -> None:
        self.sent.append(message)


async def _create(monkeypatch: pytest.MonkeyPatch, annotations: dict[str, str]) -> _Stream:
    monkeypatch.setattr(nri_server, "get_current_system", lambda: "x86_64-linux")
    monkeypatch.setattr(nri_server, "NRI_VM_BUSYBOX", str(BUSYBOX))
    monkeypatch.setattr(nri_server, "unprepared", lambda _sources, _files: None)
    request = nri_pb2.CreateContainerRequest()
    request.pod.annotations.update(annotations)
    request.pod.uid = "0e6a3d4c-8f2b-4a51-9c3e-2d7f1b6a5e90"
    request.container.name = "build"
    request.container.id = "c0"
    request.container.annotations["io.kubernetes.cri.image-name"] = "ghcr.io/nixidae/nixkube/scratch:1.0.2"
    stream = _Stream(request)
    plugin = nri_server.NriPlugin.__new__(nri_server.NriPlugin)
    # The error handler reports a refusal as an event, in the background.
    plugin.tasks = SimpleNamespace(start_soon=lambda *_args, **_kwargs: None)  # type: ignore[assignment]
    await plugin.CreateContainer(stream)
    return stream


SANDBOX = {SANDBOX_ANNOTATION: "build", SHELL_ANNOTATION: SH, LAUNCHER_ANNOTATION: LAUNCH}


@pytest.mark.asyncio
async def test_a_sandbox_without_a_farm_or_its_own_store_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(GRPCError, match="pod store of its own"):
        await _create(monkeypatch, SANDBOX)


@pytest.mark.asyncio
async def test_an_excluded_sandbox_is_refused_not_left_unsandboxed(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty adjustment would start the builder with the pod's namespaces and no filter."""
    annotations = {**SANDBOX, CONTAINER_VOLUME_PREFIX + "build": "buildstore", "nixkube/build-exclude": "true"}
    with pytest.raises(GRPCError, match="excluded"):
        await _create(monkeypatch, annotations)
