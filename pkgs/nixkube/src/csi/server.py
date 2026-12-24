# SPDX-License-Identifier: Apache-2.0

import contextlib
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from functools import partial, wraps
from pathlib import Path
from typing import Any, ClassVar

import anyio
import anyio.abc
import anyio.to_thread
import structlog
from grpclib import GRPCError
from grpclib.const import Status
from grpclib.server import Server, Stream
from kr8s import NotFoundError
from kr8s.asyncio.objects import Pod

from csi import csi_grpc, csi_pb2

from .. import presentation
from ..bundle_controller import read_bundle
from ..cache import schedule_copy_to_cache
from ..constants import (
    CSI_COMPOSEFS,
    CSI_GCROOTS,
    CSI_SOCKET_PATH,
    CSI_VOLUMES,
    HOST_STORE,
    KUBE_NODE_NAME,
    KUBE_POD_NAME,
    NAMESPACE,
)
from ..errors import CSIError, MountError
from ..event_reason import EventReason
from ..events import report_event
from ..kube_docs import Volume, pod_doc
from ..metrics import (
    VOLUME_MOUNTS,
    VOLUME_PREPARE_DURATION,
    VOLUME_UNMOUNTS,
    VOLUMES_PUBLISHED,
)
from ..mount_threads import in_mount_thread
from ..nix import (
    build_pod_packages,
    build_primary_package,
    get_closure_paths,
    get_current_system,
    node_store,
    open_node_store,
)
from ..nri.annotations import parse_pod_exclude
from ..nri.bundle import (
    KEY_ATTRIBUTE,
    PATHS_ANNOTATION,
    PathsRefused,
    entry_store_path,
    parse_values,
    resource_names,
)
from ..presentation import Presentation
from ..store_server import wait_for_store_server
from ..tracing import annotate, publish_span, step
from ..volume import (
    bind_store_disk,
    bind_writable,
    cleanup_failed_volume,
    detach_farm,
    is_farm,
    is_mount,
    mount_farm,
    mount_runner_store,
    mount_volume,
    own_store,
    prepare_volume,
    unmount_sync,
)
from . import composefs
from .cleanup import TARGET_FILE, cleanup_stale_entries, collect_active_volume_handles
from .identity import IdentityServicer
from .storedisk import STORE_VOLUME_ATTRIBUTE, StoreDisk, StoreDiskError, store_disk

_NIXKUBE_DRIVERS = {"nixkube", "nix.csi.store"}
PRESENTATION_ATTRIBUTE = "presentation"
"""A volume attribute: `farm` asks for one read-only bind per store path, published as the volume's `nix`
directory, to be mounted at `/nix` with no `subPath` and `readOnly: true`. Absent: nixkube chooses."""
RUNNER_STORE_ATTRIBUTE = "runnerStore"
"""A volume attribute of a writable farm: a store path whose references' closure nixkube binds as a runner build
pod's own store (`volume.RUNNER_STORE`). pynixd's central writes it (`kubernetes.RUNNER_STORE_ATTRIBUTE`)."""


def asks_for_farm(volume: Volume) -> bool:
    return volume.get("csi", {}).get("volumeAttributes", {}).get(PRESENTATION_ATTRIBUTE) == Presentation.FARM


async def check_csi_volume_mounts(pod: Pod) -> None:
    """Emit warning events for nixkube CSI volumes with common mount misconfigurations.

    Checks two conditions for each nixkube CSI volume in the pod spec:
    - MissingSubPath: a volumeMount exists without subPath='nix', which causes
      the volume root (not the nix/ subtree) to be mounted, making /nix/store
      paths inaccessible at the expected location. A farm volume is its `nix`
      directory already, and wants no subPath: FarmSubPath when it has one,
      because kubelet's subPath bind drops the farm's binds.
    - MissingNixMount: no container mounts the volume at /nix, so /nix/store
      paths will never be reachable regardless of subPath.
    """
    spec = pod_doc(pod).get("spec", {})
    all_containers = spec.get("containers", []) + spec.get("initContainers", [])

    for volume in spec.get("volumes", []):
        if volume.get("csi", {}).get("driver") not in _NIXKUBE_DRIVERS:
            continue
        vol_name = volume["name"]

        vol_mounts = [
            (container, vm)
            for container in all_containers
            for vm in container.get("volumeMounts", [])
            if vm["name"] == vol_name
        ]

        farm = asks_for_farm(volume)
        for container, vm in vol_mounts:
            if farm and vm.get("subPath"):
                await report_event(
                    pod,
                    reason=EventReason.FARM_SUB_PATH,
                    note=(
                        f"Volume '{vol_name}' in container '{container['name']}' asks for a farm and is mounted"
                        f" with subPath '{vm['subPath']}'. A subPath bind drops the farm's mounts: mount it at"
                        " /nix with no subPath."
                    ),
                    event_type="Warning",
                )
            elif not farm and not vm.get("subPath"):
                await report_event(
                    pod,
                    reason=EventReason.MISSING_SUB_PATH,
                    note=(
                        f"Volume '{vol_name}' in container '{container['name']}' "
                        f"mounted at '{vm['mountPath']}' is missing subPath='nix'. "
                        f"Nix store paths will not be accessible at the mount point."
                    ),
                    event_type="Warning",
                )

        if not any(vm["mountPath"] == "/nix" for _, vm in vol_mounts):
            await report_event(
                pod,
                reason=EventReason.MISSING_NIX_MOUNT,
                note=(
                    f"Volume '{vol_name}' has no mount at '/nix' in any container. "
                    f"Nix store paths will not be accessible."
                ),
                event_type="Warning",
            )


def csi_error_handler[S, Req, Resp, T](
    func: Callable[[S, Stream[Req, Resp]], Awaitable[T]],
) -> Callable[[S, Stream[Req, Resp]], Coroutine[Any, Any, T]]:
    """Decorator for CSI handlers: logs exceptions, emits events, and re-raises as gRPC errors.

    Wraps CSI handler methods to catch exceptions, emit Kubernetes events for debugging,
    and convert them to appropriate gRPC error codes. The event of a ``CSIError`` is on its
    ``pod``, and one with no pod gets no event (nixidae/nixidae#2122). The event of any other
    exception, a plain ``GRPCError`` included, is on nixkube's own pod.
    """

    @wraps(func)
    async def wrapper(self: S, stream: Stream[Req, Resp]) -> T:
        handler_logger = structlog.get_logger(f"nixkube.csi.{func.__name__.lower()}")
        try:
            return await func(self, stream)
        except Exception as e:
            handler_logger.exception("handler_failed")

            # Emit events for all exceptions
            if isinstance(e, CSIError):
                # CSIError should already have pod set from the operation
                if e.pod:
                    await report_event(
                        e.pod,
                        reason=e.reason,
                        note=e.message,
                        logs=e.logs,
                        event_type="Warning",
                    )
            else:
                # Unexpected exception: emit event (pod will be fetched if needed)
                await report_event(
                    None,
                    reason=EventReason.INTERNAL_ERROR,
                    note=f"{func.__name__} failed: {type(e).__name__}",
                    logs=str(e),
                    event_type="Warning",
                )

            # Re-raise as GRPCError
            if isinstance(e, GRPCError):
                raise
            raise GRPCError(Status.INTERNAL, f"{type(e).__name__}: {e}") from e

    return wrapper


def _sweep(gone: set[str]) -> None:
    """Remove what no volume uses. `gone`: volumes unpublished since the last sweep, which kubelet still lists."""
    cleanup_stale_entries(collect_active_volume_handles() - gone)


class Sweeper:
    """One sweep at a time, in a thread, for every unpublish that asked since the last one.

    A sweep reads every gcroot, volume and vol_data.json on the node. Run once per unpublish and on the loop,
    sweeps held sg1's loop for 69 s during a burst of ~60 unpublishes per node, and the liveness probe killed
    the driver (issue #1829)."""

    def __init__(self) -> None:
        self._gone: set[str] = set()
        self._wanted = anyio.Event()

    def request(self, volume_id: str) -> None:
        self._gone.add(volume_id)
        self._wanted.set()

    async def run(self) -> None:
        log = structlog.get_logger("nixkube.csi.sweep")
        while True:
            await self._wanted.wait()
            self._wanted = anyio.Event()
            gone, self._gone = self._gone, set()
            try:
                await in_mount_thread(_sweep, gone)
            except Exception:
                log.exception("stale_cleanup_failed")
                await _report_sweep_failure(log)


async def _report_sweep_failure(log: Any) -> None:  # structlog's `get_logger` answers `Any`
    """A Warning event on this driver's own pod: a sweep has no pod of its own."""
    try:
        controller_pod = Pod(
            {
                "metadata": {
                    "name": KUBE_POD_NAME,
                    "namespace": NAMESPACE,
                },
            },
            namespace=NAMESPACE,
        )
        await report_event(
            controller_pod,
            reason=EventReason.VOLUME_CLEANUP_FAILED,
            note="Failed to clean up stale CSI volumes",
            event_type="Warning",
        )
    except Exception:
        log.warning("cleanup_event_failed", exc_info=True)


def _record_target(volume_root: Path, target_path: str) -> None:
    volume_root.mkdir(parents=True, exist_ok=True)
    (volume_root / TARGET_FILE).write_text(target_path)


def _take_down(target_path: Path, volume_root: Path) -> bool:
    """Unmount a published target and its farm. Answers whether a mount was there. Blocking."""
    mounted = is_mount(target_path)
    if mounted:
        unmount_sync(target_path, detach=is_farm(volume_root))
    # A farm's binds stay in this namespace after the pod's copy goes.
    detach_farm(volume_root)
    return mounted


class KeyedLocks:
    """A lock per key, removed once no caller holds or waits on it.

    Reference counting holds the map at the number of keys in use, not the
    number ever seen, so a tenant-controlled key space (a unique ``nixExpr``
    per pod) cannot grow it without bound (nixidae/security#37).

    Each key keeps one ``anyio.Lock``, so a task that takes one key's lock
    twice raises rather than deadlocks.
    """

    def __init__(self) -> None:
        self._locks: dict[str, tuple[anyio.Lock, int]] = {}

    def ref(self, key: str) -> anyio.Lock:
        """Return the key's lock and count one more holder. Pair with `unref`.

        The count rises before the caller awaits the lock, so a second caller
        keeps the object alive while the first holds it. The event loop is
        single threaded, so these map operations never interleave with an
        await.
        """
        entry = self._locks.get(key)
        lock, count = entry if entry is not None else (anyio.Lock(), 0)
        self._locks[key] = (lock, count + 1)
        return lock

    def unref(self, key: str) -> None:
        """Drop one holder of the key's lock, removing it at zero."""
        lock, count = self._locks[key]
        if count <= 1:
            del self._locks[key]
        else:
            self._locks[key] = (lock, count - 1)

    @contextlib.asynccontextmanager
    async def guard(self, key: str) -> AsyncIterator[None]:
        """Hold the key's lock for the block, then drop the reference."""
        lock = self.ref(key)
        try:
            async with lock:
                yield
        finally:
            self.unref(key)


class NodeServicer(csi_grpc.NodeBase):
    # `NodePublishVolume` takes the per-volume lock, then nests a lock on the
    # build input and one on the pod uid, all in `volume_locks`. It evicts an
    # idle key, so the build-input key (tenant text) does not grow the map
    # (nixidae/security#37).
    volume_locks: ClassVar[KeyedLocks] = KeyedLocks()

    def __init__(self, system: str, plugin_name: str, tasks: anyio.abc.TaskGroup):
        self.system = system
        self.plugin_name = plugin_name
        # Required, and not defaulted to None: a servicer with nowhere to put
        # a background copy would drop every copy silently.
        self.tasks = tasks
        self.sweeper = Sweeper()
        tasks.start_soon(self.sweeper.run, name="csi-sweep")

    async def _bundle_entry(self, pod: Pod, namespace: str, key: str, store_path: str | None) -> str:
        """The store path the pod's NixKubeBundle holds under *key* for this node's system."""
        if store_path is not None:
            raise MountError(
                f"the volume names both {self.system} and {KEY_ATTRIBUTE}", logs="", status=Status.INVALID_ARGUMENT
            )
        annotations = pod_doc(pod).get("metadata", {}).get("annotations") or {}
        value = annotations.get(PATHS_ANNOTATION)
        if value is None:
            raise MountError(
                f"the volume names {KEY_ATTRIBUTE}, and the pod names no NixKubeBundle in {PATHS_ANNOTATION}",
                logs="",
                status=Status.INVALID_ARGUMENT,
            )
        # A volume belongs to the pod, not to one container: it takes the pod's resource only when there is one.
        try:
            names = resource_names(value)
        except PathsRefused as error:
            raise MountError(str(error), logs="", status=Status.INVALID_ARGUMENT) from error
        if len(names) != 1:
            raise MountError(
                f"the volume names {KEY_ATTRIBUTE}, and the pod names {len(names)} NixKubeBundles in"
                f" {PATHS_ANNOTATION}: a volume needs one",
                logs="",
                status=Status.INVALID_ARGUMENT,
            )
        (name,) = names
        try:
            resource = await read_bundle(namespace, name)
        except NotFoundError as error:
            raise MountError(
                f"NixKubeBundle {namespace}/{name} is not there", logs="", status=Status.UNAVAILABLE
            ) from error
        try:
            return entry_store_path(parse_values(resource.raw, self.system), key)
        except PathsRefused as error:
            raise MountError(str(error), logs="", status=Status.FAILED_PRECONDITION) from error

    @csi_error_handler
    async def NodePublishVolume(
        self,
        stream: Stream[csi_pb2.NodePublishVolumeRequest, csi_pb2.NodePublishVolumeResponse],
    ) -> None:
        logger = structlog.get_logger("nixkube.csi.nodepublishvolume")
        start_time = time.perf_counter()
        started_ns = time.time_ns()
        request = await stream.recv_message()
        if request is None:
            raise GRPCError(Status.INVALID_ARGUMENT, "NodePublishVolumeRequest is None")

        if not request.volume_context.get("csi.storage.k8s.io/ephemeral"):
            raise GRPCError(
                Status.INVALID_ARGUMENT,
                "This CSI driver only supports ephemeral volumes",
            )

        asked = request.volume_context.get(PRESENTATION_ATTRIBUTE)
        if asked not in (None, Presentation.FARM):
            raise GRPCError(
                Status.INVALID_ARGUMENT,
                f"volume attribute {PRESENTATION_ATTRIBUTE}={asked!r}: the one value is {Presentation.FARM!r}",
            )
        farm = asked == Presentation.FARM
        store_volume = request.volume_context.get(STORE_VOLUME_ATTRIBUTE)
        if store_volume is not None and not farm:
            raise GRPCError(
                Status.INVALID_ARGUMENT,
                f"volume attribute {STORE_VOLUME_ATTRIBUTE} needs {PRESENTATION_ATTRIBUTE}: {Presentation.FARM}",
            )
        # No overlay over a farm: overlayfs does not follow a lower layer's submounts. A writable farm has its
        # store on the pod's disk instead.
        if farm and store_volume is None and not request.readonly:
            raise GRPCError(
                Status.INVALID_ARGUMENT,
                f"a farm volume is read-only: set readOnly: true, or {STORE_VOLUME_ATTRIBUTE} for a writable store",
            )
        if store_volume is not None and request.readonly:
            raise GRPCError(Status.INVALID_ARGUMENT, f"a volume with {STORE_VOLUME_ATTRIBUTE} is writable")
        runner_root = request.volume_context.get(RUNNER_STORE_ATTRIBUTE)
        if runner_root is not None and store_volume is None:
            raise GRPCError(
                Status.INVALID_ARGUMENT, f"volume attribute {RUNNER_STORE_ATTRIBUTE} needs {STORE_VOLUME_ATTRIBUTE}"
            )

        context = request.volume_context
        attributes = {
            "nixkube.volume_id": request.volume_id,
            "nixkube.node": KUBE_NODE_NAME,
            "k8s.pod.name": context.get("csi.storage.k8s.io/pod.name", ""),
            "k8s.namespace.name": context.get("csi.storage.k8s.io/pod.namespace", ""),
            "k8s.pod.uid": context.get("csi.storage.k8s.io/pod.uid", ""),
        }
        # One store for the whole publish: the connection that fetched a path
        # is still open when the path is rooted (`nix/node_store.py`).
        with publish_span(context, started_ns, attributes):
            await wait_for_store_server()
            async with open_node_store():
                await self._publish(
                    stream,
                    request,
                    logger.bind(volume_id=request.volume_id),
                    farm=farm,
                    store_volume=store_volume,
                    runner_root=runner_root,
                    start_time=start_time,
                )

    async def _publish(
        self,
        stream: Stream[csi_pb2.NodePublishVolumeRequest, csi_pb2.NodePublishVolumeResponse],
        request: csi_pb2.NodePublishVolumeRequest,
        log: Any,  # structlog's `get_logger` answers `Any`
        *,
        farm: bool,
        store_volume: str | None,
        runner_root: str | None,
        start_time: float,
    ) -> None:
        """`NodePublishVolume` past its argument checks, inside its span: each step a child span."""
        lock = self.volume_locks.ref(request.volume_id)
        try:
            with step("volume lock"):
                await lock.acquire()
        except BaseException:
            # Cancelled while waiting for the lock: drop the reference, so the
            # key is evicted rather than left behind.
            self.volume_locks.unref(request.volume_id)
            raise
        try:
            gc_root = CSI_GCROOTS / request.volume_id
            volume_root = CSI_VOLUMES / request.volume_id

            # Fetch pod for event reporting and package extraction
            pod_name = request.volume_context["csi.storage.k8s.io/pod.name"]
            pod_namespace = request.volume_context["csi.storage.k8s.io/pod.namespace"]
            pod_uid = request.volume_context["csi.storage.k8s.io/pod.uid"]

            log = log.bind(
                pod=f"{pod_namespace}/{pod_name}",
                target_path=request.target_path,
            )
            log.info("publishing_volume")

            # Already published. Say so and touch nothing.
            #
            # The CSI spec requires this: "If the volume corresponding to the
            # volume_id has already been published at the specified
            # target_path [...] the Plugin MUST reply 0 OK". kubelet asks
            # again after every restart, because its reconstructed volume
            # state is uncertain until the driver confirms it.
            #
            # Without the guard the second call rebuilds `volume_root` --
            # which is the source of the *live* bind mount a running pod is
            # using. Measured: a kubelet restart left the resident pod's
            # mount reading
            #
            #     /nixkube/nix/var/nix-csi/volumes/csi-ff7e...//deleted
            #
            # and the re-mount refused with ENOENT, because the kernel marks
            # an unlinked directory DCACHE_CANT_MOUNT and will not mount onto
            # a mount whose root carries it. The pod kept running with an
            # empty store, which for a container whose command is a store
            # path is the worst of both worlds.
            if await in_mount_thread(partial(is_mount, Path(request.target_path))):
                log.info("already_published")
                await stream.send_message(csi_pb2.NodePublishVolumeResponse())
                return

            try:
                with step("get pod"):
                    pod = await Pod.get(pod_name, namespace=pod_namespace)
            except NotFoundError:
                # Pod was deleted before we could mount — stale request from kubelet.
                # Return success so kubelet stops retrying; it will call
                # NodeUnpublishVolume next, which will also return success.
                log.warning("pod_not_found_skip_mount")
                await stream.send_message(csi_pb2.NodePublishVolumeResponse())
                return

            # Validate that fetched pod matches the UID from volume context
            if pod.metadata.uid != pod_uid:
                raise RuntimeError(f"Pod UID mismatch: {pod.metadata.uid} != {pod_uid}")

            # If the pod is terminating, mounting makes no sense — it's going away.
            # Return success to break kubelet's retry loop; it will call
            # NodeUnpublishVolume to clean up.
            if pod_doc(pod).get("metadata", {}).get("deletionTimestamp"):
                log.info("pod_terminating_skip_mount")
                await stream.send_message(csi_pb2.NodePublishVolumeResponse())
                return

            disk: StoreDisk | None = None
            if store_volume is not None:
                try:
                    disk = store_disk(pod_doc(pod).get("spec", {}), store_volume, Path(request.target_path), pod_uid)
                except StoreDiskError as error:
                    refused = MountError(str(error), logs="", status=Status.INVALID_ARGUMENT)
                    refused.pod = pod
                    raise refused from error
                log = log.bind(store_disk=str(disk.path))

            try:
                with step("check mounts"):
                    await check_csi_volume_mounts(pod)
            except Exception:
                log.warning("csi_mount_check_failed", exc_info=True)

            # Emit deprecation warning if using compatibility driver
            if self.plugin_name == "nix.csi.store":
                try:
                    await report_event(
                        pod,
                        reason=EventReason.DEPRECATED_DRIVER_NAME,
                        note="Using deprecated nix.csi.store driver. Please migrate to nixkube driver.",
                        event_type="Warning",
                    )
                except Exception:
                    log.warning("deprecation_warning_failed", exc_info=True)

            # Build primary package from volume attributes
            try:
                store_path = request.volume_context.get(self.system)
                if (key := request.volume_context.get(KEY_ATTRIBUTE)) is not None:
                    store_path = await self._bundle_entry(pod, pod_namespace, key, store_path)
                flake_ref = request.volume_context.get("flakeRef")
                nix_expr = request.volume_context.get("nixExpr")

                # Use first non-None value as lock key (same priority as build_primary_package)
                lock_key = store_path or flake_ref or nix_expr or "null"
                with step("primary package"):
                    async with self.volume_locks.guard(lock_key):
                        primary_package = await build_primary_package(
                            store_path,
                            flake_ref,
                            nix_expr,
                            gc_root,
                        )
            except CSIError as e:
                e.pod = pod
                raise

            # Build packages from pod spec, unless the pod opted out: then
            # the volume holds its own package alone (`parse_pod_exclude`).
            annotations = pod_doc(pod).get("metadata", {}).get("annotations") or {}
            if parse_pod_exclude(annotations, self.system):
                log.info("pod_packages_excluded")
                package_paths: set[Path] = set()
            else:
                try:
                    with step("pod packages"):
                        async with self.volume_locks.guard(pod_uid):
                            package_paths = await build_pod_packages(pod, gc_root)
                except CSIError as e:
                    e.pod = pod
                    raise

            if primary_package is not None:
                package_paths.add(primary_package)
                log.debug("primary_package", path=str(primary_package))

            annotate("nixkube.paths", len(package_paths))
            if not package_paths:
                log.error("no_packages_to_mount")
                raise GRPCError(
                    Status.INVALID_ARGUMENT,
                    "No packages to mount",
                )

            try:
                shown = presentation.csi(
                    farm=farm,
                    enabled=CSI_COMPOSEFS,
                    kernel=CSI_COMPOSEFS and await composefs.available(),
                    user_namespace=pod_doc(pod).get("spec", {}).get("hostUsers") is False,
                    host_store=HOST_STORE,
                )
                log.debug("volume_presentation", presentation=str(shown))
                annotate("nixkube.presentation", str(shown))
                if shown is Presentation.COMPOSEFS:
                    with step("composefs image"):
                        image = await composefs.build_image(
                            package_paths,
                            primary_package,
                            gc_root / "composefs",
                        )
                    # The sweep cannot ask whether the volume root is a mount
                    # source: a composefs mount's source is the image. It asks
                    # whether this target is still mounted instead.
                    await in_mount_thread(_record_target, volume_root, request.target_path)
                    with step("mount"):
                        await composefs.mount(image, Path(request.target_path), request.readonly, volume_root)
                elif shown is Presentation.FARM:
                    # Before `prepare_volume`, which writes the database under the volume's `nix`.
                    if disk is not None:
                        await in_mount_thread(bind_store_disk, volume_root, disk.path)
                    with step("prepare"):
                        prepared = await prepare_volume(
                            volume_root,
                            package_paths,
                            primary_package,
                            bind_farm=True,
                            allow_hardlinks=not HOST_STORE and disk is None,
                        )
                    if disk is not None:
                        await in_mount_thread(own_store, volume_root, disk.uid, disk.gid)
                    # Past the mount budget the volume is a hardlink tree in the same place.
                    if prepared.bind_farm:
                        with step("bind farm"):
                            bound = await in_mount_thread(
                                partial(mount_farm, volume_root, prepared.paths, writable=disk is not None)
                            )
                        log.debug("farm_bound", paths=bound)
                    if runner_root is not None and disk is not None:
                        root = Path(runner_root)
                        if not prepared.bind_farm or root not in prepared.paths:
                            raise MountError(
                                f"the runner's store {runner_root} needs a bound farm that holds it", logs=""
                            )
                        # The closure of what the root refers to, as Nix's sandbox holds it: not the root itself.
                        with step("runner store"):
                            runner_paths = sorted((await get_closure_paths(node_store(), {root})) - {root})
                            bound = await in_mount_thread(
                                mount_runner_store, volume_root, runner_paths, disk.uid, disk.gid
                            )
                        log.debug("runner_store_bound", paths=bound)
                    await in_mount_thread(_record_target, volume_root, request.target_path)
                    with step("mount"):
                        if disk is not None:
                            await in_mount_thread(bind_writable, volume_root / "nix", Path(request.target_path))
                        else:
                            await mount_volume(volume_root / "nix", Path(request.target_path), readonly=True)
                elif shown is Presentation.REFUSED:
                    raise MountError(
                        "this node shares its host's store, where a volume can only be"
                        " a composefs mount, and this pod cannot have one: either it"
                        " sets hostUsers: false, and the kernel cannot idmap an overlay,"
                        f" or the composefs probe failed: {composefs.reason()}"
                        " (see nixkube_composefs_available). Issues #25 and #68.",
                        logs="",
                    )
                else:
                    await prepare_volume(
                        volume_root,
                        package_paths,
                        primary_package,
                    )
                    await mount_volume(
                        volume_root,
                        Path(request.target_path),
                        request.readonly,
                    )
                # Report successful mount with closure size and elapsed time
                elapsed = time.perf_counter() - start_time
                VOLUME_MOUNTS.labels(result="ok").inc()
                VOLUMES_PUBLISHED.inc()
                # The whole publish, and not `mount_volume` alone: realising
                # the closure is where the time goes, and a pod waits for all
                # of it. `start_time` is the top of this handler.
                VOLUME_PREPARE_DURATION.observe(elapsed)
                # In the background: the kubelet starts no container before this handler answers, and the
                # event took 2.6 s to create (run nkrunsplit1).
                self.tasks.start_soon(
                    partial(
                        report_event,
                        pod,
                        reason=EventReason.VOLUME_MOUNT,
                        note=f"Mounted Nix volume with {len(package_paths)} store paths in {elapsed:.2f}s",
                        event_type="Normal",
                    ),
                    name="volume-mount-event",
                )
            except CSIError as e:
                VOLUME_MOUNTS.labels(result="error").inc()
                await in_mount_thread(cleanup_failed_volume, gc_root, volume_root)
                # Attach pod to exception for decorator to emit pod-specific event
                e.pod = pod
                raise
            except Exception:
                VOLUME_MOUNTS.labels(result="error").inc()
                await in_mount_thread(cleanup_failed_volume, gc_root, volume_root)
                raise

            await stream.send_message(csi_pb2.NodePublishVolumeResponse())

            # Copy all packages to cache in background
            schedule_copy_to_cache(self.tasks, package_paths)
        finally:
            lock.release()
            self.volume_locks.unref(request.volume_id)

    @csi_error_handler
    async def NodeUnpublishVolume(
        self,
        stream: Stream[csi_pb2.NodeUnpublishVolumeRequest, csi_pb2.NodeUnpublishVolumeResponse],
    ) -> None:
        logger = structlog.get_logger("nixkube.csi.nodeunpublishvolume")
        request = await stream.recv_message()
        if request is None:
            raise GRPCError(Status.INVALID_ARGUMENT, "NodeUnpublishVolumeRequest is None")

        log = logger.bind(
            volume_id=request.volume_id,
            target_path=request.target_path,
        )
        log.info("unpublishing_volume")

        async with self.volume_locks.guard(request.volume_id):
            target_path = Path(request.target_path)
            volume_root = CSI_VOLUMES / request.volume_id

            # CRITICAL: This handler MUST NOT return success unless the mount is
            # fully gone. If we return OK while the mount persists, kubelet considers
            # the volume cleaned up and won't retry — leaving pods stuck in
            # Terminating indefinitely, requiring manual node-level intervention.
            #
            # CSI driver is responsible for unmounting only, not for removing the
            # kubelet-managed mount directory (that's kubelet's job).
            try:
                mounted = await in_mount_thread(_take_down, target_path, volume_root)
            except Exception:
                # Counted before it propagates. A node that cannot unmount
                # leaves pods in Terminating, and this is the series that
                # says so before somebody opens a shell on the node.
                VOLUME_UNMOUNTS.labels(result="error").inc()
                raise
            if mounted:
                VOLUME_UNMOUNTS.labels(result="ok").inc()
                VOLUMES_PUBLISHED.dec()
                log.debug("unmounted")
            else:
                # Not counted either way. Kubelet retries an unpublish, so a
                # path already gone is a repeat of work that was done, and
                # counting it would inflate the total over the mounts.
                log.debug("not_mounted")

            # The sweep removes this volume's gcroot and root, and any a failed
            # unpublish left. Later, and once for a burst: the answer does not
            # wait for it.
            self.sweeper.request(request.volume_id)

            await stream.send_message(csi_pb2.NodeUnpublishVolumeResponse())

    @csi_error_handler
    async def NodeGetCapabilities(
        self,
        stream: Stream[csi_pb2.NodeGetCapabilitiesRequest, csi_pb2.NodeGetCapabilitiesResponse],
    ) -> None:
        request = await stream.recv_message()
        if request is None:
            raise GRPCError(Status.INVALID_ARGUMENT, "NodeGetCapabilitiesRequest is None")
        await stream.send_message(csi_pb2.NodeGetCapabilitiesResponse(capabilities=[]))

    @csi_error_handler
    async def NodeGetInfo(self, stream: Stream[csi_pb2.NodeGetInfoRequest, csi_pb2.NodeGetInfoResponse]) -> None:
        request = await stream.recv_message()
        if request is None:
            raise GRPCError(Status.INVALID_ARGUMENT, "NodeGetInfoRequest is None")
        await stream.send_message(csi_pb2.NodeGetInfoResponse(node_id=KUBE_NODE_NAME))

    async def NodeGetVolumeStats(
        self, stream: Stream[csi_pb2.NodeGetVolumeStatsRequest, csi_pb2.NodeGetVolumeStatsResponse]
    ) -> None:
        raise GRPCError(Status.UNIMPLEMENTED, "NodeGetVolumeStats not implemented")

    async def NodeExpandVolume(
        self, stream: Stream[csi_pb2.NodeExpandVolumeRequest, csi_pb2.NodeExpandVolumeResponse]
    ) -> None:
        raise GRPCError(Status.UNIMPLEMENTED, "NodeExpandVolume not implemented")

    async def NodeStageVolume(
        self, stream: Stream[csi_pb2.NodeStageVolumeRequest, csi_pb2.NodeStageVolumeResponse]
    ) -> None:
        raise GRPCError(Status.UNIMPLEMENTED, "NodeStageVolume not implemented")

    async def NodeUnstageVolume(
        self, stream: Stream[csi_pb2.NodeUnstageVolumeRequest, csi_pb2.NodeUnstageVolumeResponse]
    ) -> None:
        raise GRPCError(Status.UNIMPLEMENTED, "NodeUnstageVolume not implemented")


async def csi_serve(plugin_name: str | None = None, socket_path: Path | None = None) -> None:
    logger = structlog.get_logger("nixkube.csi.serve")
    if socket_path is None:
        socket_path = Path(CSI_SOCKET_PATH)
    if plugin_name is None:
        plugin_name = "nixkube"
    await anyio.Path(socket_path.parent).mkdir(parents=True, exist_ok=True)
    await anyio.Path(socket_path).unlink(missing_ok=True)

    identity_servicer = IdentityServicer(plugin_name)

    # The group the handlers put their background copies in. Cancelled on the
    # way out, so a copy dies with the server that started it instead of
    # outliving a restart.
    async with anyio.create_task_group() as tasks:
        # Pod will be fetched and cached on first use via get_nixkube_pod()
        node_servicer = NodeServicer(get_current_system(), plugin_name, tasks)

        server = Server(
            [
                identity_servicer,
                node_servicer,
            ]
        )

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(socket_path))
            sock.listen(128)

            await server.start(sock=sock)
            logger.info("csi_listening", socket=str(socket_path))
            await server.wait_closed()
        except Exception:
            sock.close()
            await anyio.Path(socket_path).unlink(missing_ok=True)
            raise
        finally:
            tasks.cancel_scope.cancel()
