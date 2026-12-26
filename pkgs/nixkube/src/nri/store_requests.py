# SPDX-License-Identifier: Apache-2.0
"""A running container asks for store paths, and the plugin binds them into its pod store. nixidae/nixidae#1970.

A pod names the container in `REQUEST_ANNOTATION`. That container needs a pod store (`pod_store.py`), and its
namespace must match a pattern in `NRI_STORE_REQUEST_NAMESPACES` (`fnmatch`, so `nested-*` names
namespaces made at run time). At CreateContainer the plugin mounts a directory of that
container's own at `SOCKET_DIRECTORY`; the socket in it answers for that container alone, so a request carries no
identity.

A request is one JSON line, `{"paths": ["/nix/store/..."]}`. The plugin substitutes the closure into the node's
store, roots it under the container's directory (the volume sweep takes the roots with the container), binds each
path the container lacks read-only into its `/nix/store`, and answers one JSON line:
`{"paths": [...], "added": [...], "registration": "<nix-store --dump-db>"}`, or `{"error": "..."}`. The requester
loads the registration into whatever database it keeps: the plugin writes nothing the pod owns.

Substitution only: a store path is an opaque target (`nix/build.py`), so nothing builds, and the content is what
the node's substituters serve, as for any annotated pod. A request names paths; it cannot bring content.

The plugin only adds names. A name already mounted stays as it is: a second mount over it would hide the first,
and a reader that holds the first (a libkrun guest's overlay) then gets a stale handle. What a container holds is
read from its mountinfo, so it survives a plugin restart and a name the pod wrote itself counts for nothing.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import structlog
from anyio.streams.buffered import BufferedByteReceiveStream

from ..constants import HOST_PROC_PATH, NRI_CONTAINERS
from ..mountinfo import MountTable
from ..nix.build import realise_store_paths
from ..nix.closure import get_closure_paths
from ..nix.node_store import node_store, open_node_store
from ..store import STORE_PATH_RE
from .mount import add_to_running_container

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from anyio.abc import SocketStream, TaskGroup

logger = structlog.get_logger("nixkube.nri.storerequests")

REQUEST_ANNOTATION: Final = "nixkube.nixidae.org/store-requests"
"""The name of the container that may ask for store paths."""
SOCKET_DIRECTORY: Final = Path("/run/nixkube-store")
"""Where the container finds the socket."""
SOCKET_NAME: Final = "sock"
"""Short: a Unix socket's path holds 107 bytes, and the plugin's path to it holds a 64-character container id."""
MAX_REQUEST: Final = 1 << 20
STORE: Final = Path("/nix/store")


class RequestRefused(ValueError):
    """A request or a container this plugin does not serve. The message says why."""


@dataclass(frozen=True, slots=True)
class Limits:
    paths: int
    """Store paths mounted in the container's `/nix/store`, the pod's closure included."""
    nar_bytes: int
    """NAR bytes of the paths the container asked for."""


def requested_by(annotations: Mapping[str, str], container: str) -> bool:
    return annotations.get(REQUEST_ANNOTATION) == container


def namespace_allowed(namespace: str, allowed: Collection[str]) -> bool:
    """Whether a pattern of *allowed* matches *namespace*."""
    return any(fnmatch.fnmatchcase(namespace, pattern) for pattern in allowed)


def check_namespace(namespace: str, allowed: Collection[str]) -> None:
    if not namespace_allowed(namespace, allowed):
        raise RequestRefused(
            f"{REQUEST_ANNOTATION}: namespace {namespace!r} is not one the node lets ask for store paths"
        )


def parse_request(line: bytes) -> list[Path]:
    """The store paths a request names, sorted, each once."""
    try:
        value = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise RequestRefused(f"the request is not JSON: {error}") from error
    if not isinstance(value, dict) or not isinstance(value.get("paths"), list) or not value["paths"]:
        raise RequestRefused('a request is {"paths": ["/nix/store/..."]}, with one path or more')
    paths: set[Path] = set()
    for path in value["paths"]:
        if not isinstance(path, str) or not STORE_PATH_RE.fullmatch(path):
            raise RequestRefused(f"{path!r} is not a store path")
        paths.add(Path(path))
    return sorted(paths)


def mounted_names(mountinfo: str) -> frozenset[str]:
    """The store paths mounted in `/nix/store`, by name, in a mountinfo the container's root sees."""
    return frozenset(Path(point).name for point in MountTable.parse(mountinfo).points if Path(point).parent == STORE)


def missing(closure: Collection[Path], mounted: Collection[str]) -> list[Path]:
    """The paths of *closure* to bind. A symlink is no mount and is placed again, which leaves one there alone."""
    return sorted(path for path in closure if path.name not in mounted)


def over_limits(mounted: int, adding: int, held_bytes: int, adding_bytes: int, limits: Limits) -> str | None:
    if mounted + adding > limits.paths:
        return f"{adding} paths more would make {mounted + adding}, past this container's limit of {limits.paths}"
    if held_bytes + adding_bytes > limits.nar_bytes:
        return (
            f"{adding_bytes} NAR bytes more would make {held_bytes + adding_bytes}, past this container's limit of"
            f" {limits.nar_bytes}"
        )
    return None


def directory(container_id: str) -> Path:
    """The container's socket directory, as the plugin sees it: in the container's own, which the sweep removes."""
    return NRI_CONTAINERS / container_id / "rq"


@dataclass(slots=True)
class Served:
    container_id: str
    pid: int
    uid: int
    gid: int
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    lock: anyio.Lock = field(default_factory=anyio.Lock)
    held_bytes: int | None = None
    """NAR bytes the container asked for; counted on its first request, since the plugin started."""


class StoreRequests:
    """The sockets of the containers this node serves, one listener each."""

    def __init__(self, tasks: TaskGroup, limits: Limits) -> None:
        self.tasks = tasks
        self.limits = limits
        self.served: dict[str, Served] = {}
        self.expected: set[str] = set()
        """Containers given a socket directory at CreateContainer, armed once their store is mounted."""

    def expect(self, container_id: str) -> None:
        self.expected.add(container_id)

    def started(self, container_id: str, pid: int, uid: int, gid: int) -> None:
        """The container's pod store is mounted: arm it if CreateContainer gave it a socket."""
        if container_id in self.expected:
            self.expected.discard(container_id)
            self.arm(container_id, pid, uid, gid)

    @staticmethod
    async def prepare(container_id: str) -> Path:
        """Make the container's socket directory, for its mount at CreateContainer. Root's: the container's user
        reaches the socket, and places nothing beside it."""
        path = anyio.Path(directory(container_id))
        await path.mkdir(parents=True, exist_ok=True)
        await path.chmod(0o755)
        return Path(path)

    def arm(self, container_id: str, pid: int, uid: int, gid: int) -> None:
        """Listen for the container, once its pid is known. Again after a restart: the socket is made anew."""
        if container_id in self.served:
            return
        served = Served(container_id, pid, uid, gid)
        self.served[container_id] = served
        self.tasks.start_soon(self._listen, served, name=f"store_requests:{container_id[:12]}")

    def disarm(self, container_id: str) -> None:
        self.expected.discard(container_id)
        served = self.served.pop(container_id, None)
        if served is not None:
            served.scope.cancel()

    async def _listen(self, served: Served) -> None:
        log = logger.bind(container_id=served.container_id)
        socket = directory(served.container_id) / SOCKET_NAME
        try:
            with served.scope:
                with contextlib.suppress(FileNotFoundError):
                    await anyio.Path(socket).unlink()
                listener = await anyio.create_unix_listener(socket)
                os.chown(socket, served.uid, served.gid)
                await anyio.Path(socket).chmod(0o600)
                log.info("store_requests_listening", pid=served.pid)
                async with listener:
                    await listener.serve(lambda stream: self._handle(served, stream))
        except Exception:
            # One container's listener failing is no reason to take the plugin down.
            log.exception("store_requests_listener_failed")
            self.served.pop(served.container_id, None)

    async def _handle(self, served: Served, stream: SocketStream) -> None:
        log = logger.bind(container_id=served.container_id)
        async with stream:
            try:
                line = await BufferedByteReceiveStream(stream).receive_until(b"\n", MAX_REQUEST)
                answer = await self._answer(served, parse_request(line), log)
            except RequestRefused as error:
                log.warning("store_request_refused", reason=str(error))
                answer = {"error": str(error)}
            except Exception as error:  # noqa: BLE001 -- the requester gets the reason; the plugin goes on
                log.warning("store_request_failed", exc_info=True)
                answer = {"error": f"{type(error).__name__}: {error}"}
            await stream.send((json.dumps(answer) + "\n").encode())

    async def _answer(self, served: Served, paths: list[Path], log: structlog.BoundLogger) -> dict[str, object]:
        # object: the answer's JSON, three lists of strings and a string.
        async with served.lock, open_node_store():
            store = node_store()
            roots = NRI_CONTAINERS / served.container_id / "requested"
            await anyio.Path(roots).mkdir(parents=True, exist_ok=True)
            await realise_store_paths(
                [(path, roots / path.name) for path in paths],
                kind="request",
                error_msg=f"Failed to substitute {len(paths)} requested paths",
            )
            closure = sorted(await get_closure_paths(store, set(paths)))
            mountinfo = await anyio.Path(f"{HOST_PROC_PATH}/{served.pid}/mountinfo").read_text()
            mounted = mounted_names(mountinfo)
            adding = missing(closure, mounted)
            sizes = {path: await self._nar_size(path) for path in adding}
            if served.held_bytes is None:
                served.held_bytes = 0
            refused = over_limits(len(mounted), len(adding), served.held_bytes, sum(sizes.values()), self.limits)
            if refused is not None:
                raise RequestRefused(refused)
            if adding:
                await add_to_running_container(served.pid, adding)
                served.held_bytes += sum(sizes.values())
            # Verbatim, not through try_console: it strips each line, and the registration's blank deriver
            # lines carry meaning. Without them `nix-store --load-db` fails with "missing input".
            registration = await anyio.run_process(
                ["nix-store", "--option", "store", "local", "--dump-db", *(str(path) for path in closure)]
            )
        log.info("store_request_answered", asked=len(paths), closure=len(closure), added=len(adding))
        return {
            "paths": [str(path) for path in closure],
            "added": [str(path) for path in adding],
            "registration": registration.stdout.decode(),
        }

    @staticmethod
    async def _nar_size(path: Path) -> int:
        store = node_store()
        return int((await store.query_path_info(await store.parse_store_path(str(path)))).nar_size())
