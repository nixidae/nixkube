# SPDX-License-Identifier: Apache-2.0
import dataclasses
import json
import platform
import shutil
import time
from collections.abc import Awaitable, Callable, Coroutine
from functools import partial, wraps
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import anyio
import anyio.abc
import anyio.to_thread
import kr8s.asyncio
import structlog
from grpclib.const import Status
from grpclib.exceptions import GRPCError
from grpclib.server import Stream
from grpclib_nri import NriPlugin as NriPluginBase, NriServer
from kr8s import NotFoundError, ServerError
from kr8s.asyncio.objects import Node, Pod, new_class

from nri import nri_pb2

from .. import mountattr, presentation
from ..bundle_controller import read_bundle
from ..cache import schedule_copy_to_cache
from ..constants import (
    HOST_PROC_PATH,
    HOST_ROOT,
    HOST_STORE,
    KUBE_NODE_NAME,
    KUBELET_PODS_PATH,
    NAMESPACE,
    NIXKUBE_REGISTRY_CONTENT,
    NIXKUBE_REGISTRY_PORT,
    NODE_ROOT,
    NRI_BIND_FARM,
    NRI_COMPOSEFS,
    NRI_CONTAINERS,
    NRI_EXCLUDE_RUNTIME_HANDLERS,
    NRI_HOOK_SOCKETS,
    NRI_IMAGE_ANNOTATIONS,
    NRI_PLUGIN_IDX,
    NRI_PLUGIN_NAME,
    NRI_REGISTRY_ENABLED,
    NRI_RUNTIME_SOCKET,
    NRI_STORE_REQUEST_MAX_BYTES,
    NRI_STORE_REQUEST_MAX_PATHS,
    NRI_STORE_REQUEST_NAMESPACES,
    NRI_SWEEP_INTERVAL_SECONDS,
    NRI_VM_BUSYBOX,
    NRI_VM_RUNTIME_HANDLERS,
)
from ..cri import get_cri_socket, list_container_ids
from ..csi import composefs
from ..event_reason import EventReason
from ..events import report_event
from ..metrics import (
    NRI_BUILD_DURATION,
    NRI_BUILDS,
    NRI_BUILDS_IN_FLIGHT,
    NRI_CONTAINERS_SEEN,
    NRI_STATE_CHANGES,
)
from ..nix import fetch_packages, get_closure_paths, get_current_system, node_store, open_node_store
from ..presentation import Presentation
from ..store import RESULT_ANNOTATION, extract_store_paths
from ..store_server import wait_for_store_server
from ..supervision import detach
from ..volume import prepare_volume
from . import workers
from .annotations import (
    NIX_STORE,
    ResultRefused,
    StoreMountRefused,
    container_result,
    extract_container_store_paths,
    extract_store_closure_paths,
    parse_nix_exclude,
    parse_nix_rw,
    parse_store_mounts,
    pod_store_result,
    resolves_in_container,
)
from .builds import BuildRegistry
from .bundle import (
    CONTAINER_LISTS,
    KIND,
    PATHS_ANNOTATION,
    PLURAL,
    VERSION,
    PathsRefused,
    Substituted,
    Values,
    container_resource,
    parse_values,
    substitute_container,
)
from .cgroup import (
    DELEGATE_ANNOTATION,
    NODE_MEMORY_ANNOTATION,
    delegation_mounts,
    give_settings_back,
    names,
    node_memory_mounts,
)
from .cleanup import garbage_collect_stale_volumes, schedule_garbage_collection
from .mount import OciConfig, kernel_supports_ro, kernel_supports_rw, mount_in_container, rootfs_of
from .pod_store import (
    CONTAINER_CLOSURE_PREFIX,
    CONTAINER_VOLUME_PREFIX,
    NRI_STORE_LABEL,
    PodStore,
    PodStoreRefused,
    outside,
    pod_store_request,
    prepare_pod_store,
    seen_store,
)
from .registry import run_registry
from .rootinit import Init, Plan, check_user, parse_id_map, plan
from .sandbox import (
    RUNNER_LABEL,
    farm_source,
    runner_store,
    sandbox_adjustment,
    sandbox_files,
    sandbox_request,
    setup_sources,
    store_path_of,
    unprepared,
)
from .store_requests import (
    SOCKET_DIRECTORY,
    Limits,
    RequestRefused,
    StoreRequests,
    check_namespace,
    namespace_allowed,
    requested_by,
)
from .vm import (
    ALIVE,
    FAILED,
    READY,
    host_source,
    is_excluded_runtime,
    is_vm_runtime,
    mark,
    prepare_waiter,
    refusal,
    waiter_args,
)
from .zmq import ZeroMQServer

NixKubeBundle = new_class(KIND, version=VERSION, namespaced=True, plural=PLURAL)

# How a container gets its /nix. `docs/architecture/nri-container.md` tells it without the code.
#
# 1. `CreateContainer` finds the store paths, adds a createRuntime hook (`nri-wait`) to the container and starts the
#    build task. It cannot wait for the paths itself: the runtime gives an NRI request 2 s, and a hook as long as it
#    needs.
# 2. The build task fetches the paths through the node's store server. The GC roots are links in
#    `NRI_CONTAINERS`/<container id>. A heartbeat every 10 s keeps the hook from its 30 s timeout.
# 3. The runtime runs the hook after it made the container's mount namespace and before pivot_root. The hook sends the
#    container's pid and bundle over ZeroMQ (`zmq.py`), and waits.
# 4. The build task prepares the closure as `presentation.nri` decides: a composefs image, a bind farm or a hardlink
#    tree. A mount worker, a process of its own, then attaches it in the container's namespace (`mount.py`).
# 5. The build task publishes the result, the hook ends with it, and the container starts or fails.
# 6. The sweep (`cleanup.py`) removes the container's directory: on REMOVE_CONTAINER, on each Synchronize and
#    periodically, because not every removal sends an event.
#
# A VM runtime has no hook and no namespace mount, because the hook's pid is the hypervisor's: see `vm.py`.


class _Handles(Protocol):
    tasks: anyio.abc.TaskGroup


def nri_error_handler[S: _Handles, Req, Resp, T](
    func: Callable[[S, Stream[Req, Resp]], Awaitable[T]],
) -> Callable[[S, Stream[Req, Resp]], Coroutine[Any, Any, T]]:
    """Decorator for NRI handlers: logs exceptions and reports events."""

    @wraps(func)
    async def wrapper(self: S, stream: Stream[Req, Resp]) -> T:
        handler_logger = structlog.get_logger(f"nixkube.nri.{func.__name__.lower()}")
        try:
            return await func(self, stream)
        except Exception as e:
            handler_logger.exception("handler_failed")
            # In the background: the error must reach the runtime within its request timeout (2 s). containerd
            # takes a timeout as fatal (nri `plugin.go:1022`): it closes the plugin and creates the container
            # with no adjustment, so a refused build sandbox started without the sandbox (measured).
            self.tasks.start_soon(
                partial(
                    report_event,
                    None,
                    reason=EventReason.INTERNAL_ERROR,
                    note=f"{func.__name__} failed: {type(e).__name__}",
                    logs=str(e),
                    event_type="Warning",
                ),
                name="handler-failed-event",
            )
            raise

    return wrapper


class NriPlugin(NriPluginBase):
    """NRI plugin with ZeroMQ build coordination."""

    def __init__(
        self,
        zmq_server: ZeroMQServer,
        cri_socket: Path,
        tasks: anyio.abc.TaskGroup,
    ):
        """Initialize the NRI plugin with ZeroMQ and CRI socket coordination.

        Args:
            zmq_server: ZeroMQ server for build task coordination and PID/bundle reporting
            cri_socket: Path to the CRI socket for container introspection
            tasks: the group the builds and sweeps run in, owned by `nri_serve`
        """
        logger = structlog.get_logger("nixkube.nri.init")
        # Call NirPluginBase init that registers plugin and which events we listen to
        super().__init__(
            [
                nri_pb2.Event.CREATE_CONTAINER,  # Inject stores into containers
                nri_pb2.Event.REMOVE_CONTAINER,  # Cleanup hardlink farm volumes
            ]
        )
        self.zmq_server = zmq_server
        self.cri_socket = cri_socket
        self.tasks = tasks
        self.pod_store_locks: dict[Path, anyio.Lock] = {}
        self.store_requests = StoreRequests(
            tasks, Limits(paths=NRI_STORE_REQUEST_MAX_PATHS, nar_bytes=NRI_STORE_REQUEST_MAX_BYTES)
        )
        # Pods of a Synchronize that comes in parts, until the last part: a container's pod may be in an earlier one.
        self.sync_pods: dict[str, nri_pb2.PodSandbox] = {}
        # Find nri-wait binary on PATH (a dependency of the nixkube package)
        self.nri_wait_bin = shutil.which("wait")
        logger.debug("nri_wait_resolved", binary=self.nri_wait_bin)

    @nri_error_handler
    async def CreateContainer(
        self, stream: Stream[nri_pb2.CreateContainerRequest, nri_pb2.CreateContainerResponse]
    ) -> None:
        structlog.contextvars.clear_contextvars()
        logger = structlog.get_logger("nixkube.nri.createcontainer")
        req: nri_pb2.CreateContainerRequest | None = await stream.recv_message()
        if req is None:
            raise RuntimeError("CreateContainer received no request")
        structlog.contextvars.bind_contextvars(
            pod={"namespace": req.pod.namespace, "name": req.pod.name},
            container={"name": req.container.name, "id": req.container.id},
        )
        logger.debug("create_container", runtime_handler=req.pod.runtime_handler)

        # First, before the build sandbox too: nothing nixkube adds is welcome in a confidential pod.
        if is_excluded_runtime(req.pod.runtime_handler, NRI_EXCLUDE_RUNTIME_HANDLERS):
            logger.info("runtime_excluded", runtime_handler=req.pod.runtime_handler)
            NRI_CONTAINERS_SEEN.labels(result="excluded_runtime").inc()
            await stream.send_message(nri_pb2.CreateContainerResponse(adjust=nri_pb2.ContainerAdjustment()))
            return

        # Before the store injection: the builder has a farm at /nix, which the sandbox narrows to its store. On
        # the NRI store route it has a pod store of its own instead, and goes on into the injection (`sandbox.py`).
        sandbox = sandbox_request(req.pod.annotations)
        sandboxed: nri_pb2.ContainerAdjustment | None = None
        sandbox_binds: tuple[tuple[Path, Path], ...] = ()
        if sandbox is not None and sandbox.container == req.container.name:
            if not NRI_VM_BUSYBOX:
                raise RuntimeError("NRI_VM_BUSYBOX is not set, so the build sandbox cannot set its host name")
            sources = setup_sources(req.container.mounts)
            files = {
                source for source in sources.values() if await anyio.Path(HOST_ROOT / source.lstrip("/")).is_file()
            }
            # A GRPCError: its message reaches the pod's event; any other exception says only that one failed.
            if (refused := unprepared(sources, files)) is not None:
                raise GRPCError(Status.FAILED_PRECONDITION, refused)
            if sandbox.farm is None:
                if CONTAINER_VOLUME_PREFIX + req.container.name not in req.pod.annotations:
                    raise GRPCError(
                        Status.FAILED_PRECONDITION,
                        f"the build sandbox names no farm, so it needs a pod store of its own:"
                        f" {CONTAINER_VOLUME_PREFIX}{req.container.name}",
                    )
                try:
                    sandboxed = sandbox_adjustment(
                        sandbox,
                        req.container,
                        machine=platform.machine(),
                        busybox=host_source(Path(NRI_VM_BUSYBOX), NODE_ROOT),
                        farm=None,
                    )
                    sandbox_binds = tuple((Path(file), Path(to)) for file, to in sandbox_files(sandbox))
                except ValueError as error:
                    raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
                logger.info("build_sandbox", network=sandbox.network, route="nri-store")
        if sandbox is not None and sandbox.container == req.container.name and sandboxed is None:
            try:
                # A path for the runtime, on the node: the kubelet's root is /var/lib/kubelet there.
                farm = farm_source(KUBELET_PODS_PATH, req.pod.uid, sandbox.farm)
                adjust = sandbox_adjustment(
                    sandbox,
                    req.container,
                    machine=platform.machine(),
                    busybox=host_source(Path(NRI_VM_BUSYBOX), NODE_ROOT),
                    farm=farm,
                )
            except ValueError as error:
                raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
            # Not the farm's store in its place: that one holds the controller's closure too.
            if not await anyio.Path(HOST_ROOT / runner_store(farm).lstrip("/")).is_dir():
                raise GRPCError(
                    Status.FAILED_PRECONDITION,
                    f"the pod's farm has no runner store at {runner_store(farm)}: its volume names no runnerStore",
                )
            logger.info("build_sandbox", network=sandbox.network)
            NRI_CONTAINERS_SEEN.labels(result="build_sandbox").inc()
            await stream.send_message(nri_pb2.CreateContainerResponse(adjust=adjust))
            return

        # Check if /nix is already mounted (e.g., by a CSI volume) to avoid collision
        if any(m.destination == "/nix" for m in req.container.mounts):
            if sandboxed is not None:
                raise GRPCError(Status.FAILED_PRECONDITION, "the build sandbox mounts a /nix of its own")
            delegated, node_memory = (
                names(
                    annotation,
                    req.pod.annotations,
                    req.container.name,
                    namespace=req.pod.namespace,
                    own_namespace=NAMESPACE,
                )
                for annotation in (DELEGATE_ANNOTATION, NODE_MEMORY_ANNOTATION)
            )
            logger.debug("nix_already_mounted", cgroup_delegated=delegated, node_memory=node_memory)
            NRI_CONTAINERS_SEEN.labels(result="already_mounted").inc()
            mounts = []
            parent = req.pod.linux.cgroup_parent
            if delegated and node_memory:
                raise GRPCError(
                    Status.FAILED_PRECONDITION,
                    f"{NODE_MEMORY_ANNOTATION} names the container that builds: name another one",
                )
            if delegated:
                mounts = delegation_mounts(parent)
            elif node_memory:
                mounts = await node_memory_mounts(parent)
            resp = nri_pb2.CreateContainerResponse(adjust=nri_pb2.ContainerAdjustment(mounts=mounts))
            await stream.send_message(resp)
            return

        system = get_current_system()

        # Before anything reads the container's environment. A container that
        # asked to be left alone must not have its store paths extracted, let
        # alone realised on the node. See `parse_nix_exclude`.
        if parse_nix_exclude(req.pod.annotations, req.container.name, system):
            # Without the injection the builder would run without its sandbox.
            if sandboxed is not None:
                raise GRPCError(Status.FAILED_PRECONDITION, "the build sandbox on the NRI store route is excluded")
            logger.info("injection_excluded")
            NRI_CONTAINERS_SEEN.labels(result="excluded").inc()
            resp = nri_pb2.CreateContainerResponse(adjust=nri_pb2.ContainerAdjustment())
            await stream.send_message(resp)
            return

        # A pod store: the pod's closure, or the container's own, on an emptyDir (`pod_store.py`).
        try:
            pod_store = pod_store_request(req.pod.annotations, req.pod.uid, req.container, KUBELET_PODS_PATH)
            seen = seen_store(req.pod.annotations, req.pod.uid, req.container, KUBELET_PODS_PATH)
        except PodStoreRefused as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        if seen is not None:
            if pod_store is None:
                raise GRPCError(Status.FAILED_PRECONDITION, "a container that sees another's store needs its own")
            roots = extract_store_closure_paths(req.pod.annotations, seen.container, system, CONTAINER_CLOSURE_PREFIX)
            pod_store = dataclasses.replace(pod_store, sees=dataclasses.replace(seen, roots=frozenset(roots)))
        requests = requested_by(req.pod.annotations, req.container.name)
        if requests:
            if pod_store is None:
                raise GRPCError(Status.FAILED_PRECONDITION, "a container that asks for store paths needs a pod store")
            try:
                check_namespace(req.pod.namespace, NRI_STORE_REQUEST_NAMESPACES)
            except RequestRefused as error:
                raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        if sandbox_binds:
            if pod_store is None:
                raise GRPCError(Status.FAILED_PRECONDITION, "the build sandbox's pod store is not there")
            pod_store = dataclasses.replace(pod_store, binds=sandbox_binds)
        # A builder's spec names its outputs, which no store holds before the build: its store is its closure
        # annotation alone, as Nix's sandbox holds the inputs alone.
        wanted = set() if sandbox_binds else extract_container_store_paths(req, system)
        values: Values | None = None
        substituted = Substituted(args=None, env={})
        substituted_paths: set[Path] = set()
        try:
            paths_name = container_resource(
                req.pod.annotations.get(PATHS_ANNOTATION),
                req.container.name,
                await container_image(req.pod, req.container),
                req.pod.namespace,
                NIXKUBE_REGISTRY_PORT,
            )
        except PathsRefused as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        if paths_name is not None and not sandbox_binds:
            values = await bundle_values_for(req.pod, paths_name, system)
            try:
                substituted = substitute_container(req.container.args, req.container.env, values)
            except PathsRefused as error:
                raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
            substituted_paths = extract_store_paths([*(substituted.args or []), *substituted.env.values()])
            wanted |= substituted_paths
            logger.info(
                "store_paths_substituted",
                resource=values.name,
                args=substituted.args is not None,
                env=sorted(substituted.env),
            )
        if pod_store is not None:
            if is_vm_runtime(req.pod.runtime_handler, NRI_VM_RUNTIME_HANDLERS) or not bind_farm():
                raise GRPCError(
                    Status.FAILED_PRECONDITION,
                    "a pod store is a bind farm in the container's mount namespace, which this node or runtime"
                    " cannot make",
                )
            store_paths = (
                extract_store_closure_paths(req.pod.annotations, req.container.name, system, CONTAINER_CLOSURE_PREFIX)
                | substituted_paths
            )
        else:
            store_paths = wanted
        init = values.init if values is not None else None
        if init is not None:
            if is_vm_runtime(req.pod.runtime_handler, NRI_VM_RUNTIME_HANDLERS):
                raise GRPCError(
                    Status.FAILED_PRECONDITION,
                    f"{KIND} {values.name if values else ''} has an init, and a VM runtime keeps the container's root"
                    " filesystem out of NRI's reach",
                )
            store_paths = store_paths | init.store_paths()
            logger.info(
                "root_init",
                must_exist=len(init.must_exist),
                dirs=len(init.dirs),
                copies=len(init.copies),
                links=len(init.links),
            )
        try:
            result = (
                pod_store_result(req.pod.annotations, system)
                if pod_store is not None
                else container_result(req.pod.annotations, req.container.name, system)
            )
        except ResultRefused as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        if values is not None and values.result is not None:
            if result is not None:
                raise GRPCError(
                    Status.FAILED_PRECONDITION,
                    f"the pod names a result twice: in {RESULT_ANNOTATION} and in {KIND} {values.name}",
                )
            result = values.result
        if result is not None:
            logger.info("result", path=str(result))
            store_paths = store_paths | {result}
            if pod_store is not None:
                pod_store = dataclasses.replace(pod_store, result=result)
        if store_paths:
            logger.info(
                "extracted_store_paths",
                count=len(store_paths),
                store_paths=sorted(str(p) for p in store_paths),
            )

        # Parse store mount annotations (nixkube/[container-name/]path), filtered by system.
        # A source that is not a store path or the result link is refused here, before any
        # mount is attempted: the bind runs as the node's root (nixidae/security#31).
        try:
            store_mounts = parse_store_mounts(req.pod.annotations, req.container.name, system)
        except StoreMountRefused as error:
            raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error
        if store_mounts:
            logger.info(
                "parsed_store_mounts",
                count=len(store_mounts),
                store_mounts={str(k): str(v) for k, v in store_mounts.items()},
            )

        # Parse RW flag (nixkube/pod-rw or nixkube/{container-name}-rw), filtered by system. A pod store is
        # writable, and a farm needs no overlay.
        nix_rw = pod_store is not None or parse_nix_rw(req.pod.annotations, req.container.name, system)
        if nix_rw and pod_store is None:
            logger.info("nix_rw_requested")
            # Verify kernel supports new mount API for overlayfs (6.5+)
            if not kernel_supports_rw():
                logger.error("nix_rw_kernel_unsupported")
                raise RuntimeError("RW overlay mounts not supported on this kernel (requires Linux 6.5+)")

        adjust = sandboxed if sandboxed is not None else nri_pb2.ContainerAdjustment()
        args = list(req.container.args) if substituted.args is None else substituted.args
        if substituted.args is not None:
            adjust.args.extend(args)
        adjust.env.extend(nri_pb2.KeyValue(key=key, value=value) for key, value in substituted.env.items())
        if requests:
            sockets = await StoreRequests.prepare(req.container.id)
            adjust.mounts.append(
                nri_pb2.Mount(
                    destination=str(SOCKET_DIRECTORY),
                    type="bind",
                    source=str(host_source(sockets, NODE_ROOT)),
                    options=["rbind", "nosuid", "nodev", "noexec"],
                )
            )
            self.store_requests.expect(req.container.id)
            logger.info("store_requests_offered", socket_directory=str(SOCKET_DIRECTORY))

        # Enable NRI build if we have storepaths to inject
        if store_paths:
            container_id = req.container.id

            logger.info("store_injection_enabled", count=len(store_paths))

            try:
                # Create Pod object for event reporting
                pod = Pod(
                    {
                        "metadata": {
                            "name": req.pod.name,
                            "namespace": req.pod.namespace,
                            "uid": req.pod.uid,
                        },
                    },
                    namespace=req.pod.namespace,
                )

                vm = is_vm_runtime(req.pod.runtime_handler, NRI_VM_RUNTIME_HANDLERS)
                if vm:
                    if not NRI_VM_BUSYBOX:
                        raise RuntimeError("NRI_VM_BUSYBOX is not set, so a VM container cannot wait for its /nix")
                    tree = NRI_CONTAINERS / container_id / "nix"
                    await prepare_waiter(tree, NRI_VM_BUSYBOX)
                    source = host_source(tree, NODE_ROOT)
                    adjust.mounts.append(
                        nri_pb2.Mount(
                            destination="/nix",
                            type="bind",
                            source=str(source),
                            options=["rbind", "ro"],
                        )
                    )
                    del adjust.args[:]
                    adjust.args.extend(waiter_args(args))
                    logger.info(
                        "vm_waiter_injected",
                        runtime_handler=req.pod.runtime_handler,
                        source=str(source),
                    )
                else:
                    # Inject OCI hook to wait for build completion and report PID+bundle
                    if self.nri_wait_bin is None:
                        raise RuntimeError("nri-wait binary not found on PATH, wait hook won't be able to execute")
                    coreutils_container = await anyio.to_thread.run_sync(lambda: shutil.which("coreutils"))
                    if coreutils_container is None:
                        raise RuntimeError("coreutils not found on PATH")
                    coreutils_host = NODE_ROOT / Path(coreutils_container).relative_to("/")
                    hook = nri_pb2.Hook(
                        path=str(coreutils_host),
                        args=[
                            "chroot",  # somehow this works in OCI hooks but not --coreutils-prog=chroot....
                            str(NODE_ROOT),
                            self.nri_wait_bin,
                        ],
                        env=[
                            f"NRI_QUERY_SOCKET={NRI_HOOK_SOCKETS}/wait-req.sock",
                            f"NRI_PUB_SOCKET={NRI_HOOK_SOCKETS}/wait-pub.sock",
                            "NRI_TIMEOUT=30",
                        ],
                    )
                    adjust.hooks.create_runtime.append(hook)
                    logger.info(
                        "hook_injected",
                        nri_wait_bin=self.nri_wait_bin,
                        coreutils_host=coreutils_host,
                    )

                # Spawn build task to build store paths and namespace-mount them into the container
                if container_id not in self.zmq_server.pending_builds:
                    self.zmq_server.pending_builds.add(container_id)
                    logger.info("build_task_spawning", count=len(store_paths))
                    try:
                        detach(
                            self.tasks,
                            self._spawn_build_task,
                            container_id,
                            req.container.name,
                            pod,
                            store_paths,
                            store_mounts,
                            nix_rw,
                            vm,
                            pod_store,
                            wanted,
                            result,
                            init,
                            name="nri_build",
                        )
                    except Exception:
                        # `start_soon` refuses once the group is closing, with
                        # `RuntimeError: This task group is not active`. The id
                        # would then name a build that never starts: the sweep
                        # skips that volume, and every later removal pays the
                        # full cancel timeout waiting for nothing.
                        self.zmq_server.pending_builds.discard(container_id)
                        raise
                else:
                    logger.warning("build_already_pending")

                NRI_CONTAINERS_SEEN.labels(result="injected").inc()

            except Exception:
                NRI_CONTAINERS_SEEN.labels(result="error").inc()
                logger.exception("volume_setup_failed")
        else:
            NRI_CONTAINERS_SEEN.labels(result="no_paths").inc()

        resp = nri_pb2.CreateContainerResponse(adjust=adjust)
        await stream.send_message(resp)

    @nri_error_handler
    async def StateChange(self, stream: Stream[nri_pb2.StateChangeEvent, nri_pb2.Empty]) -> None:
        structlog.contextvars.clear_contextvars()
        logger = structlog.get_logger("nixkube.nri.statechange")
        event: nri_pb2.StateChangeEvent | None = await stream.recv_message()
        if event is None:
            raise RuntimeError("StateChange received no event")

        event_name = nri_pb2.Event.Name(event.event)
        # The label is the enum's name, so the series count is the enum's size.
        NRI_STATE_CHANGES.labels(event=event_name).inc()
        structlog.contextvars.bind_contextvars(
            nri_event=event_name,
            pod={"namespace": event.pod.namespace, "name": event.pod.name},
        )

        # Only include container info if this is a container event (container exists and has a name)
        if event.container and event.container.name:
            container_info: dict[str, str | int] = {
                "name": event.container.name,
                "state": nri_pb2.ContainerState.Name(event.container.state),
            }
            if event.container.exit_code:
                container_info["exit_code"] = event.container.exit_code
            structlog.contextvars.bind_contextvars(container=container_info)

        logger.info("state_change")

        # Cleanup stale hardlink farm volumes when container is removed
        if event.event == nri_pb2.Event.REMOVE_CONTAINER:
            self.store_requests.disarm(event.container.id)
            if names(
                NODE_MEMORY_ANNOTATION,
                event.pod.annotations,
                event.container.name,
                namespace=event.pod.namespace,
                own_namespace=NAMESPACE,
            ):
                detach(self.tasks, give_settings_back, name="node-settings")
            schedule_garbage_collection(
                self.tasks,
                self.cri_socket,
                event.container.id or None,
                self.zmq_server.pending_builds,
            )

        await stream.send_message(nri_pb2.Empty())

    async def Configure(self, stream: Stream[nri_pb2.ConfigureRequest, nri_pb2.ConfigureResponse]) -> None:
        await super().Configure(stream)
        self.tasks.start_soon(label_runner_node, name="runner-label")

    @nri_error_handler
    async def Synchronize(self, stream: Stream[nri_pb2.SynchronizeRequest, nri_pb2.SynchronizeResponse]) -> None:
        """Sweep after every (re)connection to the runtime.

        A container that went away while the runtime was down sends no
        REMOVE_CONTAINER, so its volume stayed until the next removal of any
        container. Measured after a containerd restart: 59 s, the period of
        kubelet's container GC.
        """
        logger = structlog.get_logger("nixkube.nri.synchronize")
        req: nri_pb2.SynchronizeRequest | None = await stream.recv_message()
        logger.info("synchronize", containers=len(req.containers) if req else 0)
        await stream.send_message(nri_pb2.SynchronizeResponse())
        if req is not None:
            self.sync_pods.update((pod.id, pod) for pod in req.pods)
            self._rearm_store_requests(req.containers)
        # A long list comes in parts; `more` marks every part but the last.
        if req is not None and req.more:
            return
        self.sync_pods.clear()
        detach(self.tasks, give_settings_back, name="node-settings")
        schedule_garbage_collection(self.tasks, self.cri_socket, building=self.zmq_server.pending_builds)

    def _rearm_store_requests(self, containers: Any) -> None:
        """Listen again for the running containers that ask for store paths: a restart of the plugin lost the
        listeners, and the sockets are in their directories still. Any: protobuf's repeated field."""
        log = structlog.get_logger("nixkube.nri.synchronize")
        for container in containers:
            pod = self.sync_pods.get(container.pod_sandbox_id)
            if pod is None or container.state != nri_pb2.ContainerState.CONTAINER_RUNNING or not container.pid:
                continue
            if not requested_by(pod.annotations, container.name) or not container.HasField("user"):
                continue
            if not namespace_allowed(pod.namespace, NRI_STORE_REQUEST_NAMESPACES):
                continue
            self.store_requests.arm(container.id, container.pid, container.user.uid, container.user.gid)
            log.info("store_requests_rearmed", container_id=container.id, pid=container.pid)

    async def _pump_build_progress(self, container_id: str, vm: bool) -> None:
        """Periodically publish build progress heartbeats to reset nri-wait timeout.

        Runs until the group around it is cancelled, which is how the build
        stops it. The cancellation is not caught: a pump that returned
        normally would leave that group waiting on nothing.
        """
        while True:
            await anyio.sleep(10)
            await self.zmq_server.publish_build_progress(container_id)
            if vm:
                await mark(NRI_CONTAINERS / container_id / "nix", ALIVE)

    async def _spawn_build_task(
        self,
        container_id: str,
        container_name: str,
        pod: Pod,
        store_paths: set[Path],
        store_mounts: dict[Path, Path] | None = None,
        nix_rw: bool = False,
        vm: bool = False,
        pod_store: PodStore | None = None,
        wanted: set[Path] | None = None,
        result: Path | None = None,
        init: Init | None = None,
    ) -> None:
        """Run the build inside a scope the volume sweep can cancel.

        The scope is attached to the registry rather than created there,
        because the container id is registered by the NRI handler and this
        task starts later. A removal that arrives in that window is honoured
        when the scope arrives (issue #64).
        """
        scope = anyio.CancelScope()
        self.zmq_server.pending_builds.attach(container_id, scope)
        with scope:
            await self._run_build_task(
                container_id,
                container_name,
                pod,
                store_paths,
                store_mounts,
                nix_rw,
                vm,
                pod_store,
                wanted,
                result,
                init,
            )

    async def _run_build_task(
        self,
        container_id: str,
        container_name: str,
        pod: Pod,
        store_paths: set[Path],
        store_mounts: dict[Path, Path] | None = None,
        nix_rw: bool = False,
        vm: bool = False,
        pod_store: PodStore | None = None,
        wanted: set[Path] | None = None,
        result: Path | None = None,
        init: Init | None = None,
    ) -> None:
        """Realize store paths, link into the volume, then namespace-mount store mounts.

        Periodically pumps progress updates to reset nri-wait timeout.

        Reports its own failure and does not re-raise. It runs in the group
        that holds the NRI server, and one container's build failing is not a
        reason to take the plugin down.
        """
        log = structlog.get_logger("nixkube.nri.buildtask").bind(container_id=container_id)
        log.info("build_task_started", count=len(store_paths), vm=vm)
        tree = NRI_CONTAINERS / container_id / "nix"
        started = time.monotonic()
        NRI_BUILDS_IN_FLIGHT.inc()
        try:
            # If no store paths to build, just mark as done
            if not store_paths:
                log.info("no_store_paths")
                self.zmq_server.build_status[container_id] = {"status": "done"}
                await self.zmq_server.publish_build_complete(container_id)
                self.zmq_server.pending_builds.discard(container_id)
                NRI_BUILDS.labels(result="ok").inc()
                return

            # The pump keeps nri-wait's timeout reset while the build runs. It
            # gets a group of its own, cancelled on the way out, so it cannot
            # outlive the build it reports on however that build ends.
            async with anyio.create_task_group() as pump:
                pump.start_soon(self._pump_build_progress, container_id, vm)
                log.debug("progress_pump_started")
                try:
                    await wait_for_store_server()
                    async with open_node_store():
                        if vm:
                            await self._build_for_vm(log, container_id, store_paths, store_mounts, nix_rw, result)
                        elif pod_store is not None:
                            await self._build_pod_store(
                                log, container_id, store_paths, wanted or set(), pod_store, store_mounts, init
                            )
                        else:
                            await self._build_and_mount(
                                log, container_id, store_paths, store_mounts, nix_rw, result, init
                            )
                finally:
                    pump.cancel_scope.cancel()

            if vm:
                await mark(tree, READY)
            log.info("build_task_completed")
            self.zmq_server.build_status[container_id] = {"status": "done"}
            log.debug("build_status_updated")
            await self.zmq_server.publish_build_complete(container_id)
            self.zmq_server.pending_builds.discard(container_id)
            log.info("removed_from_pending")

            # Copy all packages to cache in background
            schedule_copy_to_cache(self.tasks, store_paths)

            # Report successful build
            await report_event(
                pod,
                reason=EventReason.BUILD_SUCCEEDED,
                note=f"Successfully built {len(store_paths)} store path(s)",
                event_type="Normal",
            )
            NRI_BUILDS.labels(result="ok").inc()
        except Exception as e:
            NRI_BUILDS.labels(result="error").inc()
            log.exception("build_task_failed")
            self.zmq_server.pending_builds.discard(container_id)
            reason = failure_reason(e)
            # So the hook fails now, with the reason, instead of after its
            # timeout with none.
            self.zmq_server.build_status[container_id] = {
                "status": "failed",
                "reason": reason,
            }
            await self.zmq_server.publish_build_failed(container_id, reason)
            if vm:
                await mark(tree, FAILED, f"nixkube: {reason}\n")

            # Report failed build
            await report_event(
                pod,
                reason=EventReason.BUILD_FAILED,
                note=f"Failed to build store paths for container {container_name}",
                logs=reason,
                event_type="Warning",
            )
        finally:
            # Here and not only in the two paths above. `pending_builds` is
            # what the volume sweep reads to decide a build is still filling
            # a directory (issue #64), and a cancelled task leaves neither
            # of those paths: `CancelledError` is a BaseException, so
            # `except Exception` does not see it. An id left behind would
            # pin that container's farm against both collection rules for
            # the life of the process.
            self.zmq_server.pending_builds.discard(container_id)
            NRI_BUILDS_IN_FLIGHT.dec()
            NRI_BUILD_DURATION.observe(time.monotonic() - started)

    async def _build_and_mount(
        self,
        log: Any,
        container_id: str,
        store_paths: set[Path],
        store_mounts: dict[Path, Path] | None,
        nix_rw: bool,
        result: Path | None = None,
        init: Init | None = None,
    ) -> None:
        """Realize the closure, link it in, then mount it into the namespace.

        Split from `_spawn_build_task` so the progress pump's task group wraps
        exactly this and nothing else.
        """
        volume_path = NRI_CONTAINERS / container_id
        log.debug("fetch_packages_starting", count=len(store_paths))
        await fetch_packages(store_paths, volume_path)
        log.debug("fetch_packages_done")

        shown = presentation.nri(
            vm=False,
            enabled=NRI_COMPOSEFS,
            kernel=NRI_COMPOSEFS and await composefs.available(),
            bind_farm=bind_farm(),
            host_store=HOST_STORE,
        )
        log.debug("nix_presentation", presentation=str(shown))
        farm_paths = None
        image = None
        if shown is Presentation.COMPOSEFS:
            # The image references its closure, so this out-link roots both.
            built = await composefs.build_image(store_paths, result, volume_path / "composefs")
            image = built / composefs.IMAGE
        else:
            # A farm binds the closure in the mount worker and leaves nothing
            # on disk; the hardlink path fills the volume here instead. Issue
            # #65. A host-store node has only the farm: a hardlink out of the
            # host's store fails with EXDEV. Issue #25.
            prepared = await prepare_volume(
                volume_path,
                store_paths,
                result,
                bind_farm=shown is Presentation.FARM,
                allow_hardlinks=not HOST_STORE,
            )
            # `prepared.bind_farm`, not `shown`: the volume may have fallen
            # back to a hardlink tree, and then there is nothing to bind.
            farm_paths = prepared.paths if prepared.bind_farm else None

        nix_tree_path = volume_path / "nix"
        pid, rootfs, mounts, uid = await self._container_target(log, container_id, store_mounts)
        init_plan = None if init is None else await plan_init(init, pid, uid)

        log.info(
            "namespace_mounting",
            pid=pid,
            mounts=len(mounts),
            farm=len(farm_paths) if farm_paths else 0,
            composefs=image is not None,
        )
        await mount_in_container(pid, rootfs, nix_tree_path, mounts, nix_rw, farm_paths, image, init=init_plan)

    async def _container_target(
        self, log: Any, container_id: str, store_mounts: dict[Path, Path] | None
    ) -> tuple[int, str, list[tuple[Path, Path]], int]:
        """The container's pid and rootfs, once its createRuntime hook reports them, its store mounts, and the uid
        it runs as."""
        log.debug("pid_bundle_waiting")
        container_info = await self.zmq_server.wait_for_pid(container_id)
        log.debug("pid_bundle_received", pid=container_info[0] if container_info else None)
        if container_info is None:
            raise RuntimeError(f"No PID/bundle received for container={container_id!r}, cannot mount /nix")
        pid, bundle = container_info

        rootfs = await reachable_rootfs(pid, bundle)
        if rootfs is None:
            raise RuntimeError(
                f"the container's rootfs is not reachable through pid {pid}, so"
                " NRI cannot mount /nix into it. A sandboxed runtime such as"
                " gVisor or Kata keeps it out of the host's reach; mount the"
                " store with a CSI volume instead."
            )

        mounts = []
        for container_path, store_path in (store_mounts or {}).items():
            if resolves_in_container(store_path):
                mounts.append((store_path, container_path))
                continue
            found = await anyio.Path(store_path).resolve()
            resolved = Path(found)
            # A store path may hold a symlink that leaves the store. Resolved on the node, such a
            # source would bind a node file; refuse it rather than bind outside the store
            # (nixidae/security#31).
            if not resolved.is_relative_to(NIX_STORE):
                raise ValueError(
                    f"store mount source {store_path!r} resolves to {resolved!r}, outside {NIX_STORE}; "
                    "the node will not bind it"
                )
            if not await found.exists():
                raise ValueError(
                    f"Invalid store path in annotation: {store_path!r} → {container_path!r} "
                    f"(resolved: {resolved!r} does not exist)"
                )
            mounts.append((resolved, container_path))
        return pid, rootfs, mounts, await container_uid(pid, bundle)

    async def _build_pod_store(
        self,
        log: Any,
        container_id: str,
        store_paths: set[Path],
        wanted: set[Path],
        store: PodStore,
        store_mounts: dict[Path, Path] | None,
        init: Init | None = None,
    ) -> None:
        """The container's `/nix` on its pod's emptyDir: the pod's closure, bound in the mount worker
        (`pod_store.py`). The gc roots are the container's, which the volume sweep takes with it."""
        seen = store.sees
        # The bound files' store paths are on the node and rooted, but not in the store: `/bin/launcher` is no input.
        bound = {Path(store_path_of(PurePosixPath(file))) for file, _ in store.binds}
        await fetch_packages(
            store_paths | wanted | bound | (seen.roots if seen else set()), NRI_CONTAINERS / container_id
        )
        closure = sorted(await get_closure_paths(node_store(), store_paths))
        if missing := outside(closure, wanted):
            raise PodStoreRefused(
                f"the container names {len(missing)} store paths outside its store's closure, which is all its"
                f" store holds: {', '.join(str(path) for path in missing[:3])}"
            )
        await self._prepare_pod_store(log, store, closure)
        also: list[tuple[Path, list[Path], Path]] = []
        if seen is not None:
            seen_closure = sorted(await get_closure_paths(node_store(), set(seen.roots)))
            await self._prepare_pod_store(log, seen.store, seen_closure)
            also.append((seen.store.disk, seen_closure, seen.destination))

        pid, rootfs, mounts, uid = await self._container_target(log, container_id, store_mounts)
        if await anyio.to_thread.run_sync(mountattr.user_namespace_of, HOST_PROC_PATH, pid) is not None:
            raise PodStoreRefused(
                "a pod store needs hostUsers: true: one store, shared, cannot be idmapped per container"
            )
        log.info(
            "namespace_mounting",
            pid=pid,
            mounts=len(mounts),
            farm=len(closure),
            pod_store=True,
            sees=len(also),
            binds=len(store.binds),
        )
        init_plan = None if init is None else await plan_init(init, pid, uid)
        await mount_in_container(
            pid, rootfs, store.disk, mounts, True, closure, None, also, list(store.binds), init=init_plan
        )
        self.store_requests.started(container_id, pid, store.uid, store.gid)

    async def _prepare_pod_store(self, log: Any, store: PodStore, closure: list[Path]) -> None:
        lock = self.pod_store_locks.setdefault(store.disk, anyio.Lock())
        async with lock:
            prepared = await prepare_pod_store(store, closure)
        # Not while another container holds or waits for it: a new lock beside it would let two prepare at once.
        if not lock.locked() and lock.statistics().tasks_waiting == 0:
            self.pod_store_locks.pop(store.disk, None)
        log.info("pod_store_ready", prepared=prepared, paths=len(closure), disk=str(store.disk))

    async def _build_for_vm(
        self,
        log: Any,
        container_id: str,
        store_paths: set[Path],
        store_mounts: dict[Path, Path] | None,
        nix_rw: bool,
        result: Path | None = None,
    ) -> None:
        """Fill the tree a VM already shares at /nix. See `vm.py`.

        A hardlink tree and never a farm: the VM sees the tree through
        virtio-fs, which serves files and would have to serve each farm bind
        as a submount of its own.
        """
        reason = refusal(nix_rw, store_mounts)
        if reason:
            raise RuntimeError(reason)
        shown = presentation.nri(
            vm=True,
            enabled=NRI_COMPOSEFS,
            kernel=False,
            bind_farm=bind_farm(),
            host_store=HOST_STORE,
        )
        if shown is Presentation.REFUSED:
            raise RuntimeError(
                "a VM runtime reads /nix as a hardlink tree over virtio-fs, and this"
                " node shares its host's store, where a hardlink out of it fails"
                " with EXDEV. Issue #25."
            )
        volume_path = NRI_CONTAINERS / container_id
        await fetch_packages(store_paths, volume_path)
        await prepare_volume(volume_path, store_paths, result, bind_farm=False)
        log.info("vm_tree_filled")


async def container_image(pod: nri_pb2.PodSandbox, container: nri_pb2.Container) -> str:
    """The image as the pod wrote it: from the first of `NRI_IMAGE_ANNOTATIONS` the runtime set, else from the
    pod's spec on the API server. Not the image's resolved name, which may be another name for the same digest."""
    for key in NRI_IMAGE_ANNOTATIONS:
        if image := container.annotations.get(key):
            return str(image)
    api = await kr8s.asyncio.api()
    try:
        async with api.call_api("GET", version="v1", namespace=pod.namespace, url=f"pods/{pod.name}") as response:
            spec = response.json().get("spec", {})
    except ServerError as error:
        raise GRPCError(
            Status.UNAVAILABLE, f"the runtime sets none of {', '.join(NRI_IMAGE_ANNOTATIONS)}, and the pod: {error}"
        ) from error
    for key in CONTAINER_LISTS:
        for entry in spec.get(key) or []:
            if entry.get("name") == container.name:
                return str(entry.get("image", ""))
    raise GRPCError(Status.FAILED_PRECONDITION, f"the pod spec has no container {container.name}")


async def bundle_exists(namespace: str, name: str) -> bool:
    try:
        await read_bundle(namespace, name)
    except NotFoundError:
        return False
    return True


async def bundle_values_for(pod: nri_pb2.PodSandbox, name: str, system: str) -> Values:
    """The pod's NixKubeBundle, read from the API server and not from a cache: a cache that lags the apply
    would fail the first container of a rollout. A resource not there yet fails the container, and the kubelet
    tries again."""
    try:
        resource = await read_bundle(pod.namespace, name)
    except NotFoundError as error:
        raise GRPCError(Status.FAILED_PRECONDITION, f"{KIND} {pod.namespace}/{name} is not there") from error
    try:
        return parse_values(resource.raw, system)
    except PathsRefused as error:
        raise GRPCError(Status.FAILED_PRECONDITION, str(error)) from error


async def reachable_rootfs(pid: int, bundle: str) -> str | None:
    """The rootfs mount.py will open, or None where it cannot reach one.

    Asked first so a failure can say why. runc and crun report the
    container's own pid, whose root is the host's before pivot_root. gVisor
    reports its sandbox, whose root is its own (measured, issue #74); Kata
    puts the container in a VM.
    """
    root = f"{HOST_PROC_PATH}/{pid}/root"
    try:
        config: OciConfig = json.loads(await anyio.Path(f"{root}{bundle}/config.json").read_text())
        rootfs = rootfs_of(bundle, config)
        if await anyio.Path(f"{root}{rootfs}").is_dir():
            return rootfs
    except (OSError, ValueError, KeyError):
        pass
    return None


async def container_uid(pid: int, bundle: str) -> int:
    """The uid the container's process runs as, inside its user namespace: `process.user.uid` in the bundle."""
    config = json.loads(await anyio.Path(f"{HOST_PROC_PATH}/{pid}/root{bundle}/config.json").read_text())
    return int(config.get("process", {}).get("user", {}).get("uid", 0))


async def plan_init(init: Init, pid: int, uid: int) -> Plan:
    """*init* for the mount worker: each copy's content, read from the node's store, and each id through the
    container's maps. Refused before the worker changes anything."""
    contents = {copy.source: await anyio.Path(copy.source).read_bytes() for copy in init.copies}
    check_user(init, contents, uid)
    uids = parse_id_map(await anyio.Path(f"{HOST_PROC_PATH}/{pid}/uid_map").read_text())
    gids = parse_id_map(await anyio.Path(f"{HOST_PROC_PATH}/{pid}/gid_map").read_text())
    return plan(init, uids, gids, contents)


def failure_reason(error: BaseException) -> str:
    """The messages of the errors a group wraps, not the group's own.

    The build runs inside the progress pump's task group, so its failure
    arrives as "unhandled errors in a TaskGroup (1 sub-exception)".
    """
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(failure_reason(inner) for inner in error.exceptions)
    return str(error)


async def label_runner_node() -> None:
    """Label this node as one where a runner build pod gets the sandbox, and where a pod store is made
    (`pod_store.py`) when the kernel lets the farm go read-only. A failure leaves the labels as they are."""
    logger = structlog.get_logger("nixkube.nri.runner_label")
    try:
        node = await Node.get(KUBE_NODE_NAME)
        labels = {RUNNER_LABEL: "true", NRI_STORE_LABEL: str(bind_farm()).lower()}
        await node.patch({"metadata": {"labels": labels}})
    # Anything: the plugin serves its other containers without the label.
    except Exception:  # noqa: BLE001
        logger.warning("runner_label_failed", node=KUBE_NODE_NAME, exc_info=True)
        return
    logger.info("runner_labelled", node=KUBE_NODE_NAME)


async def sweep_loop(cri_socket: Path, building: BuildRegistry) -> None:
    """The backstop for a removal that sends no REMOVE_CONTAINER."""
    while True:
        await anyio.sleep(NRI_SWEEP_INTERVAL_SECONDS)
        await garbage_collect_stale_volumes(cri_socket, building=building)


def bind_farm() -> bool:
    """NRI_BIND_FARM, on a kernel that can make the farm read-only. A farm
    without mount_setattr fails each mount (`nri/farm.py`), so such a node
    serves hardlink trees instead."""
    return NRI_BIND_FARM and mountattr.available()


async def nri_serve() -> None:
    """Run the NRI plugin server with automatic reconnection and kernel checks."""
    logger = structlog.get_logger("nixkube.nri.serve")
    await anyio.to_thread.run_sync(workers.start)

    # Test kernel capabilities at startup
    if not await anyio.to_thread.run_sync(kernel_supports_ro):
        # RO support is required; fail hard
        logger.critical("kernel_ro_unsupported")
        await report_event(
            None,
            reason=EventReason.KERNEL_INCOMPATIBLE,
            note="NRI plugin failed: kernel does not support open_tree/move_mount (requires Linux 5.2+)",
            event_type="Warning",
        )
        raise RuntimeError("Kernel does not support required mount API syscalls")

    if not await anyio.to_thread.run_sync(mountattr.available):
        if HOST_STORE:
            # A host-store node has only the farm: a hardlink out of the
            # host's store fails with EXDEV.
            logger.critical("kernel_mount_setattr_unsupported", host_store=True)
            await report_event(
                None,
                reason=EventReason.KERNEL_INCOMPATIBLE,
                note="NRI plugin failed: a host-store node needs the bind farm, and the kernel cannot make it read-only (mount_setattr, requires Linux 5.12+)",
                event_type="Warning",
            )
            raise RuntimeError("Kernel does not support mount_setattr, which the bind farm requires")
        if NRI_BIND_FARM:
            logger.warning("kernel_mount_setattr_unsupported", note="NRI serves hardlink trees, not the bind farm")
            await report_event(
                None,
                reason=EventReason.KERNEL_LIMITED,
                note="NRI plugin serves hardlink trees, not the bind farm: kernel cannot make the farm read-only (mount_setattr, requires Linux 5.12+)",
                event_type="Warning",
            )

    if not await anyio.to_thread.run_sync(kernel_supports_rw):
        # RW support is optional; warn but continue
        logger.warning(
            "kernel_rw_unsupported",
            note="RW /nix mounts will be unavailable (requires Linux 6.5+ for fsopen/fsconfig/fsmount)",
        )
        await report_event(
            None,
            reason=EventReason.KERNEL_LIMITED,
            note="NRI plugin running in RO-only mode: kernel does not support new mount API for overlayfs (fsopen/fsconfig/fsmount, requires Linux 6.5+)",
            event_type="Warning",
        )

    # Initialize ZeroMQ server
    zmq_server = ZeroMQServer()
    await zmq_server.initialize()

    # Discover CRI socket and verify connectivity. Without CRI access, garbage
    # collection of stale volumes won't work and the node will fill up.
    cri_socket = await get_cri_socket()
    containers = await list_container_ids(HOST_ROOT / cri_socket.relative_to("/"))
    logger.info("cri_connected", container_count=len(containers))

    # One group holds the REP handler and every build and sweep a handler
    # starts. The `cancel_scope.cancel()` below is what lets it close at all:
    # the REP handler waits on `recv()` and never returns, so a group that
    # waited for its children would hang on a clean exit.
    async with anyio.create_task_group() as tasks:
        plugin = NriPlugin(zmq_server, cri_socket, tasks)
        server = NriServer(
            plugin,
            socket_path=Path(NRI_RUNTIME_SOCKET),
            plugin_name=NRI_PLUGIN_NAME,
            plugin_idx=NRI_PLUGIN_IDX,
        )

        tasks.start_soon(zmq_server.start_request_handler, name="zmq-rep")
        tasks.start_soon(sweep_loop, cri_socket, zmq_server.pending_builds, name="nri-sweep")
        if NRI_REGISTRY_ENABLED:
            tasks.start_soon(
                partial(
                    run_registry,
                    port=NIXKUBE_REGISTRY_PORT,
                    netns=Path(HOST_PROC_PATH) / "1/ns/net",
                    host_root=HOST_ROOT,
                    content_root=Path(NIXKUBE_REGISTRY_CONTENT),
                    exists=bundle_exists,
                ),
                name="nri-registry",
            )

        try:
            # Start server (handles reconnection with exponential backoff internally)
            await server.start()
        finally:
            await server.close()
            zmq_server.shutdown()
            tasks.cancel_scope.cancel()
