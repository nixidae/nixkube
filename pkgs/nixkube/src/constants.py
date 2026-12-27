# SPDX-License-Identifier: Apache-2.0

"""Configuration constants and environment variable parsing.

This module is the single source of truth for all nixkube configuration. All environment
variables are read here with their defaults, and exported as module-level constants for
use throughout the application. Configuration is centralized to prevent scattered env var
reads and ensure consistent defaults across the codebase.
"""

import os
import sys
from enum import StrEnum
from importlib import metadata
from pathlib import Path


def _parse_int_env(name: str, default: str) -> int:
    """Parse an integer environment variable, exiting with a clear error on invalid input."""
    val = os.environ.get(name, default)
    try:
        return int(val)
    except ValueError:
        print(
            f"Configuration error: {name}={val!r} must be an integer",
            file=sys.stderr,
        )
        sys.exit(1)


def _parse_float_env(name: str, default: str) -> float:
    """Parse a float environment variable, exiting with a clear error on invalid input."""
    val = os.environ.get(name, default)
    try:
        return float(val)
    except ValueError:
        print(
            f"Configuration error: {name}={val!r} must be a number",
            file=sys.stderr,
        )
        sys.exit(1)


CSI_PLUGIN_NAME = "nixkube"
try:
    CSI_VENDOR_VERSION = metadata.version("nixkube")
except metadata.PackageNotFoundError:
    # When running tests or in development, package may not be installed
    CSI_VENDOR_VERSION = "dev"

# Exit code from mount command when target is already mounted
MOUNT_ALREADY_MOUNTED = 32

# Paths we base everything on.
# Remember that these are CSI pod paths not node paths.
NIX_ROOT = Path("/")
CSI_ROOT = NIX_ROOT / "nix/var/nixkube"
CSI_VOLUMES = CSI_ROOT / "volumes"
NRI_CONTAINERS = CSI_ROOT / "containers"
# The NRI hook's two sockets (`nri/zmq.py`), root's alone. Not in CSI_ROOT itself, which every user may enter.
NRI_HOOK_SOCKETS = CSI_ROOT / "hook"
CSI_GCROOTS = NIX_ROOT / "nix/var/nix/gcroots/nixkube"

# Configurable via kubenix option: nodeBuildTimeout (default: 300)
# Set via NIX_BUILD_TIMEOUT environment variable
NIX_BUILD_TIMEOUT: float = _parse_float_env("NIX_BUILD_TIMEOUT", "300")

# huggorm runs every store call on one shared thread pool, 4 threads by
# default, and a call queued behind a full pool waits for a free thread.
# Builds hold a thread for minutes, so they get a cap below the pool, and
# the threads above the cap stay free for short calls such as /readyz.
# Measured: 4 calls stuck on a silent socket left a live call unanswered.
NODE_STORE_THREADS: int = _parse_int_env("NODE_STORE_THREADS", "32")
NODE_STORE_BUILDS: int = _parse_int_env("NODE_STORE_BUILDS", "24")

# A tenant `flakeRef` or `nixExpr` builds through one `nix build` subprocess:
# a full evaluator in the node pod, which has no memory limit. A tenant that
# fans out pods with distinct expressions runs one evaluator per pod, so
# without a cap the node thrashes (nixidae/security#36). This bounds the
# concurrent tenant evaluator subprocesses. It is below `NODE_STORE_BUILDS`
# because an evaluator is heavier than a daemon realisation. A guest memory
# measurement can tune it; override with NODE_CLI_BUILDS.
NODE_CLI_BUILDS: int = _parse_int_env("NODE_CLI_BUILDS", "8")

# How many of them one namespace runs, so its pods cannot hold every turn while
# the mounts of the others wait (nixidae/security#66). Half, unless
# `nixkube.nodeBuilds.perNamespace` says otherwise.
NODE_CLI_BUILDS_PER_NAMESPACE: int = _parse_int_env(
    "NODE_CLI_BUILDS_PER_NAMESPACE", str(max(1, (NODE_CLI_BUILDS + 1) // 2))
)

# How long a mount waits for a turn. Below the kubelet's own two minutes for a
# publish, so the pod's event says why it waits.
NODE_CLI_BUILD_WAIT: float = _parse_float_env("NODE_CLI_BUILD_WAIT", "60")

# Every composefs mount builds its image through a `nix build` too. The image
# expression is node-written, and every presentation-composefs mount needs it,
# so it gets a pool apart from the tenant one: a tenant fan-out that fills
# NODE_CLI_BUILDS must not block an unrelated mount's image, and a storePath
# mount must never wait on a tenant build. Override with NODE_COMPOSEFS_BUILDS.
NODE_COMPOSEFS_BUILDS: int = _parse_int_env("NODE_COMPOSEFS_BUILDS", "8")

NAMESPACE = os.environ.get("KUBE_NAMESPACE", "nixkube")

# Simple string check is fine - value controlled by easykubenix (always "true" or "false")
PYNIXD_ENABLED = os.environ.get("PYNIXD_ENABLED", "false") == "true"

# Whether to enable NRI plugin
# Set via NRI_ENABLED environment variable (default: true)
NRI_ENABLED = os.environ.get("NRI_ENABLED", "true") == "true"

# Prometheus metrics endpoint.
#
# On by default: a DaemonSet that cannot be scraped is one nobody can see, and
# the endpoint is read-only and carries no cluster data -- every series is
# about this node. `METRICS_ADDR` is every interface, because the scraper
# reaches a pod over the pod network and not over localhost.
#
# `"::"` and not `"0.0.0.0"`: a single-stack IPv6 cluster gives the pod a v6
# address and nothing else, and an IPv4 bind answers a scrape of it with
# ECONNREFUSED. A v6 socket also serves IPv4 while the kernel keeps its
# default `net.ipv6.bindv6only=0`, and `metrics.serve` falls back to IPv4
# where it does not.
METRICS_ENABLED = os.environ.get("METRICS_ENABLED", "true") == "true"
METRICS_PORT = int(os.environ.get("METRICS_PORT", "9099"))
METRICS_ADDR = os.environ.get("METRICS_ADDR", "::")

# nix-node's readinessProbe reads `/readyz` here (`readiness.py`). Its own
# port, because the metrics server can be switched off and readiness cannot.
READINESS_PORT = _parse_int_env("READINESS_PORT", "9810")

# The nodeEnv the deployment asks for: one store path, or JSON from system to
# store path. The same value `appstarter init` fetched from.
APPSTARTER_WANTED = os.environ.get("APPSTARTER_WANTED", "")

# Verify store paths before mounting to detect corruption early
# Set via VERIFY_STORE_PATHS environment variable
VERIFY_STORE_PATHS = os.environ.get("VERIFY_STORE_PATHS", "false") == "true"

# Share of `fs.mount-max` past which a volume falls back to a hardlink tree.
#
# Within 10% of the limit, a bind farm stops being the cheap option and starts
# being the thing that stops the next container from starting. Falling back
# costs that one volume time and disk; refusing costs it the container. The
# node says so at error level either way, because nothing outside it can see a
# mount table fill up.
MOUNT_BUDGET_FALLBACK_RATIO: float = _parse_float_env("MOUNT_BUDGET_FALLBACK_RATIO", "0.9")

# Present a container's store as one read-only bind mount per closure path,
# instead of a hardlink tree. Issue #65, and `nri/farm.py` for why.
#
# The escape hatch is the point of the variable: a node whose kernel or
# storage disagrees can go back to hardlinks without a new image.
NRI_BIND_FARM = os.environ.get("NRI_BIND_FARM", "true") == "true"

# This node's /nix is the host's. nixkube serves it on a socket of its own
# (`NIX_DAEMON_SOCKET_PATH`) and leaves garbage collection to the host. Issue #25.
HOST_STORE = os.environ.get("HOST_STORE", "false") == "true"


class StoreServer(StrEnum):
    """What answers on the node's store socket. nixidae/nixidae#1661."""

    NIX_DAEMON = "nix-daemon"
    PYNIXD = "pynixd"
    PYNIXD_DAEMONLESS = "pynixd-daemonless"


STORE_SERVER = StoreServer(os.environ.get("STORE_SERVER", StoreServer.NIX_DAEMON))

# Nix's own socket for a store at /nix: what a client finds with no
# NIX_DAEMON_SOCKET_PATH.
DEFAULT_DAEMON_SOCKET = Path("/nix/var/nix/daemon-socket/socket")

# Where every client in the pod dials the store server. The manifest sets the
# server's socket to the same path (`serverSocket` in kubenix/daemonset.nix).
NODE_STORE_SOCKET = Path(os.environ.get("NIX_DAEMON_SOCKET_PATH") or DEFAULT_DAEMON_SOCKET)

# Present a CSI volume as one composefs mount where the kernel can, and as a
# hardlink tree where it cannot. Issue #68. False keeps the hardlink tree
# everywhere, which a test cell uses so that path keeps running.
CSI_COMPOSEFS = os.environ.get("CSI_COMPOSEFS", "true") == "true"

# pynixd's build-pod mode: this node holds the seccomp profile of a build
# pod's sandbox container while it is on, and none while it is off.
# `build_pods.py`. nixidae/nixidae#1560.
BUILD_PODS_ENABLED = os.environ.get("BUILD_PODS_ENABLED", "false") == "true"
BUILD_POD_SECCOMP = os.environ.get("NIXKUBE_BUILD_POD_SECCOMP", "")
KUBELET_SECCOMP_DIR = Path(os.environ.get("KUBELET_SECCOMP_DIR", "/var/lib/kubelet/seccomp"))

# The same for an NRI container's /nix, which falls back to the bind farm.
NRI_COMPOSEFS = os.environ.get("NRI_COMPOSEFS", "true") == "true"

# RuntimeClass handlers that run each pod in a VM, such as Kata. The pod's
# /nix reaches the VM as a bind mount the runtime shares over virtio-fs, and
# not as a mount into the container's namespace. See `nri/vm.py`.
NRI_VM_RUNTIME_HANDLERS = frozenset(h for h in os.environ.get("NRI_VM_RUNTIME_HANDLERS", "kata").split(",") if h)

# RuntimeClass handlers, as shell globs, whose pods the NRI plugin leaves alone: confidential runtimes. Their
# pod brings its own store in its image, the node is outside its trust boundary, and a changed mount or argument
# fails the pod's attestation policy. nixidae/nixidae#2041.
NRI_EXCLUDE_RUNTIME_HANDLERS = frozenset(
    h
    for h in os.environ.get("NRI_EXCLUDE_RUNTIME_HANDLERS", "contrast-*,kata-*snp*,kata-*tdx*,kata-*coco*").split(",")
    if h
)

# Namespaces whose pods may ask for store paths while they run (`nri/store_requests.py`), and how much one
# container may add: paths and NAR bytes. nixidae/nixidae#1970.
NRI_STORE_REQUEST_NAMESPACES = frozenset(n for n in os.environ.get("NRI_STORE_REQUEST_NAMESPACES", "").split(",") if n)
NRI_STORE_REQUEST_MAX_PATHS = int(os.environ.get("NRI_STORE_REQUEST_MAX_PATHS", "20000"))
NRI_STORE_REQUEST_MAX_BYTES = int(os.environ.get("NRI_STORE_REQUEST_MAX_BYTES", str(64 << 30)))

# A static busybox, which a VM runs from the container's /nix to wait for
# the build. Empty where the node does not set it; a VM pod is then refused.
NRI_VM_BUSYBOX = os.environ.get("NRI_VM_BUSYBOX", "")

# The loopback registry that serves `localhost:<port>/nkb/<namespace>/<name>` (`nri/registry.py`). The
# NixKubeBundle controller reads the port too: an image on it names a resource. nixidae/nixidae#1878.
NIXKUBE_REGISTRY_PORT = int(os.environ.get("NIXKUBE_REGISTRY_PORT", "13337"))
NRI_REGISTRY_ENABLED = os.environ.get("NRI_REGISTRY_ENABLED", "true") == "true"
# The OCI layout it serves: the scratch index and both systems' blobs. Set by the package.
NIXKUBE_REGISTRY_CONTENT = os.environ.get("NIXKUBE_REGISTRY_CONTENT", "")
# Container annotations where a runtime puts the image as the pod wrote it: containerd's, then CRI-O's.
NRI_IMAGE_ANNOTATIONS = tuple(
    a
    for a in os.environ.get(
        "NRI_IMAGE_ANNOTATIONS", "io.kubernetes.cri.image-name,io.kubernetes.cri-o.ImageName"
    ).split(",")
    if a
)

# How long verifying a closure may take (`nix/verify.py`).
#
# It is the longest store call on the publish path when it runs at all, and the
# only one whose cost is bytes rather than work: it re-hashes every path.
# Measured as `nix store verify --recursive --no-trust` on nix 2.34.8 over a
# closure of 2443 paths / 11.8 GiB: 8.19s warm. Cold from disk is bounded by the disk, so this is generous on purpose
# -- it exists to stop a stuck filesystem blocking NodePublishVolume for ever,
# not to bound a slow but working node.
NIX_VERIFY_TIMEOUT: float = _parse_float_env("NIX_VERIFY_TIMEOUT", "900")

# How long a closure query may take (`nix/closure.py`). Metadata only, no
# bytes: `nix path-info --recursive` answered in well under a second for the
# closures above.
NIX_PATH_INFO_TIMEOUT: float = _parse_float_env("NIX_PATH_INFO_TIMEOUT", "120")

# How long `nix-store --dump-db | nix-store --load-db` may take. Metadata
# again, and it runs inside NodePublishVolume.
NIX_DATABASE_TIMEOUT: float = _parse_float_env("NIX_DATABASE_TIMEOUT", "300")

# CSI socket path for gRPC server
CSI_SOCKET_PATH = os.environ.get("CSI_SOCKET_PATH", "/csi/csi.sock")

# NRI runtime socket — containerd's multiplex socket we connect to
NRI_RUNTIME_SOCKET = os.environ.get("NRI_RUNTIME_SOCKET", "/var/run/nri/nri.sock")

# NRI plugin identity — sent in RegisterPlugin; must match the index prefix
# that containerd expects (two-digit zero-padded number, e.g. "69").
# Default "69" is high enough to avoid collision with early-stage plugins (00-50).
NRI_PLUGIN_NAME = os.environ.get("NRI_PLUGIN_NAME", "nixkube")
NRI_PLUGIN_IDX = os.environ.get("NRI_PLUGIN_IDX", "69")

# NRI host mount path for bind mounts (default: /var/lib/nixkube)
# Set via HOST_MOUNT_PATH environment variable from kubenix
HOST_MOUNT_PATH = Path(os.environ.get("HOST_MOUNT_PATH", "/var/lib/nixkube"))

# Where on the host this container's /nix comes from: what a path the
# runtime resolves on the host -- an OCI hook, a VM share -- has to be
# prefixed with. A host-store node's /nix is the host's own (issue #25);
# HOST_MOUNT_PATH there is only the old store that `retire` deletes.
NODE_ROOT = Path("/") if HOST_STORE else HOST_MOUNT_PATH

# Host root filesystem mounted into the daemonset container.
HOST_ROOT = Path(os.environ.get("HOST_ROOT", "/host"))

# Host /proc mounted into the daemonset for accessing container namespaces.
HOST_PROC_PATH = str(HOST_ROOT / "proc")

# Kubelet pods directory for discovering active volumes
KUBELET_PODS_PATH = Path("/var/lib/kubelet/pods")

# CSI pod metadata for event reporting (from downwardAPI)
# These are required at runtime but may be absent in test environments
KUBE_POD_NAME = os.environ.get("KUBE_POD_NAME", "unknown")
KUBE_POD_UID = os.environ.get("KUBE_POD_UID", "unknown")
KUBE_NODE_NAME = os.environ.get("KUBE_NODE_NAME", "unknown")
KUBE_HOST_IP = os.environ.get("KUBE_HOST_IP", "")

# Configurable via kubenix option: node.criSocket. Empty: the kubelet says.
CRI_SOCKET = os.environ.get("CRI_SOCKET", "")

# mount(2) flags (from sys/mount.h)
MS_RDONLY = 1
MS_NOSUID = 2
MS_NODEV = 4
MS_NOEXEC = 8
MS_REMOUNT = 32
MS_BIND = 4096
MS_REC = 16384
MS_PRIVATE = 1 << 18

# umount2(2) flag: detach the subtree now and release it when nobody uses it.
# A plain umount2 of a mount that carries submounts fails with EBUSY.
MNT_DETACH = 2

# GC loop configuration
# Set via GC_KEEP_SECONDS / GC_INTERVAL_SECONDS environment variables
GC_KEEP_SECONDS: int = _parse_int_env("GC_KEEP_SECONDS", "3600")
GC_INTERVAL_SECONDS: int = _parse_int_env("GC_INTERVAL_SECONDS", "3600")

# How often the NRI plugin sweeps volumes whose container the CRI no longer
# lists, besides on each REMOVE_CONTAINER and each reconnect. Not every
# removal sends an event: after a containerd restart, containerd removed
# containers from before it with no REMOVE_CONTAINER, and their volumes
# stayed until some other container's removal, 60 s later. Set via
# NRI_SWEEP_INTERVAL_SECONDS.
NRI_SWEEP_INTERVAL_SECONDS: float = _parse_float_env("NRI_SWEEP_INTERVAL_SECONDS", "30")

# Every nix call in the GC loop needs a deadline. The loop awaits one cycle at
# a time, so a call that never returns ends collection on that node until the
# pod restarts, and a restart re-enters the same call. Measured on a four-node
# Talos cluster: 33 hours, zero completed cycles, stores at 1.59 to 4.37 GB.
# Issue #38.
#
# The copy is the generous one: it can move a whole node's store over SSH.
GC_COPY_TIMEOUT_SECONDS: int = _parse_int_env("GC_COPY_TIMEOUT_SECONDS", "1800")
GC_PATH_INFO_TIMEOUT_SECONDS: int = _parse_int_env("GC_PATH_INFO_TIMEOUT_SECONDS", "300")
GC_DELETE_TIMEOUT_SECONDS: int = _parse_int_env("GC_DELETE_TIMEOUT_SECONDS", "1800")

# How long `cache_probe_loop` waits for pynixd to answer a ping before
# `CACHE_REACHABLE` reads 0. An in-cluster SSH ping answers in well under a
# second when pynixd is there at all.
CACHE_PING_TIMEOUT_SECONDS: float = _parse_float_env("CACHE_PING_TIMEOUT_SECONDS", "5")

# How often `cache_probe_loop` pings pynixd while it answers. After a failed
# ping the loop retries sooner, from `CACHE_PROBE_RETRY_SECONDS` doubling up
# to this. The retry lives in the loop and not in the mount's ping, for the
# reason above: a mount does not wait on pynixd.
CACHE_PROBE_INTERVAL_SECONDS: float = _parse_float_env("CACHE_PROBE_INTERVAL_SECONDS", "300")
CACHE_PROBE_RETRY_SECONDS: float = _parse_float_env("CACHE_PROBE_RETRY_SECONDS", "5")

# Cycles without one completing before the loop says so at error level. Both
# failures of #38 were silent, and on a Talos node the first visible symptom
# is the kubelet evicting pods for disk.
GC_STALL_CYCLES: int = _parse_int_env("GC_STALL_CYCLES", "3")

# How long to wait for the CRI to answer ListContainers.
#
# The volume sweep awaits this, so a runtime that never answers ends volume
# collection on that node -- the shape issue #38 measured for the nix calls in
# the GC loop, on a socket those timeouts do not cover. The plugin also asks
# once at start-up, where a hang means it never registers and every container
# created afterwards gets no /nix.
CRI_LIST_TIMEOUT_SECONDS: float = _parse_float_env("CRI_LIST_TIMEOUT_SECONDS", "30")

# How long the volume sweep waits for a cancelled build to unwind before it
# treats the volume as still in use and leaves it to the next sweep.
#
# The hardlink walk leaves at its next checkpoint, which is every 256 entries,
# so it is gone in well under a second. The wait is for the `nix build`
# subprocess above it, which has to be signalled and reaped.
NRI_BUILD_CANCEL_TIMEOUT: float = _parse_float_env("NRI_BUILD_CANCEL_TIMEOUT", "30")

# Paths baked in at build time by makeWrapperArgs (empty in dev/test environments)
SETUP_BINSH = os.environ.get("SETUP_BINSH", "")
SETUP_CACERTS = os.environ.get("SETUP_CACERTS", "")
SETUP_USRBINENV = os.environ.get("SETUP_USRBINENV", "")
