# SPDX-License-Identifier: Apache-2.0

"""Realise a volume's packages in the node's store, and root them.

Store paths go through huggorm to the node's store server: `build_paths`
substitutes them, then `add_perm_root` links each, as `nix build
--out-link` did. A path is an opaque target, so a `.drv` in a pod spec is
fetched as a file, which is also what the volume's closure mounts.

`flakeRef` and `nixExpr` still evaluate in the `nix` CLI
(`docs/node-store.md`, the client table). For both, the server's nix.conf
names the substituters: a huggorm client sends none of its own.
"""

from __future__ import annotations

import re
import tempfile
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import huggorm
import structlog

from ..constants import (
    NIX_BUILD_TIMEOUT,
    NODE_CLI_BUILD_WAIT,
    NODE_CLI_BUILDS,
    NODE_CLI_BUILDS_PER_NAMESPACE,
    NODE_COMPOSEFS_BUILDS,
    NODE_STORE_BUILDS,
)
from ..errors import BuildError, CommandTimeoutError, SubprocessError
from ..metrics import NIX_BUILD_DURATION, NIX_BUILDS
from ..store import extract_store_name, extract_store_paths
from ..subprocessing import try_console
from ..tracing import annotate, step
from .node_store import node_store

if TYPE_CHECKING:
    from kr8s.asyncio.objects import Pod

logger = structlog.get_logger("nixkube.nix")

# The URI schemes a tenant `nixExpr` or `flakeRef` may fetch from under `restrict-eval`.
# Each is a remote forge over https that cannot read a node file; `file:`,
# `path:` and a bare absolute path stay refused, so the fence holds. The
# documented example fetches nixpkgs with `github:`. See nixidae/security#34.
_FORGES: Final = ("github", "gitlab", "sourcehut")
TENANT_ALLOWED_URIS: Final = " ".join(f"{forge}:" for forge in _FORGES)

_FENCE: Final = ("--option", "restrict-eval", "true", "--option", "allowed-uris", TENANT_ALLOWED_URIS)

_FORGE_REF: Final = re.compile(rf"(?:{'|'.join(_FORGES)}):")
_REGISTRY_REF: Final = re.compile(r"(?:flake:)?([A-Za-z][A-Za-z0-9_-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*){0,2}(?:#.*)?)")

_slots: anyio.CapacityLimiter | None = None
_cli_slots: anyio.CapacityLimiter | None = None
_composefs_slots: anyio.CapacityLimiter | None = None


def _build_slots() -> anyio.CapacityLimiter:
    """At most `NODE_STORE_BUILDS` builds hold huggorm's pool at once
    (`constants.NODE_STORE_THREADS`). A wait here is cancellable; a call
    queued in the pool is not (nixidae/nixidae#1672)."""
    global _slots  # noqa: PLW0603 -- one limiter per process, made on first use inside the loop
    if _slots is None:
        _slots = anyio.CapacityLimiter(NODE_STORE_BUILDS)
    return _slots


def _cli_build_slots() -> anyio.CapacityLimiter:
    """At most `NODE_CLI_BUILDS` tenant `nix build` evaluator subprocesses run
    at once: the pool for a tenant-controlled `flakeRef` or `nixExpr`. A
    cancelled `run_console` kills and reaps its child, so this bounds
    processes, not just slots. The wait for a slot is cancellable."""
    global _cli_slots  # noqa: PLW0603 -- one limiter per process, made on first use inside the loop
    if _cli_slots is None:
        _cli_slots = anyio.CapacityLimiter(NODE_CLI_BUILDS)
    return _cli_slots


_shares: dict[str, tuple[anyio.CapacityLimiter, int]] = {}


@contextmanager
def _namespace_share(namespace: str) -> Iterator[anyio.CapacityLimiter]:
    """*namespace*'s own turns, `NODE_CLI_BUILDS_PER_NAMESPACE` of them. A build takes one before it asks for a
    turn of the node, so a namespace's queue holds none of those. Dropped with its last user: a namespace is a name
    that a tenant may choose."""
    limiter, users = _shares.get(namespace) or (anyio.CapacityLimiter(NODE_CLI_BUILDS_PER_NAMESPACE), 0)
    _shares[namespace] = (limiter, users + 1)
    try:
        yield limiter
    finally:
        _, users = _shares[namespace]
        if users == 1:
            del _shares[namespace]
        else:
            _shares[namespace] = (limiter, users - 1)


@asynccontextmanager
async def _tenant_turn(namespace: str, waiting_for: str, wait: float) -> AsyncIterator[None]:
    """A turn for one tenant evaluator, or a :class:`BuildError` that says which limit it met."""
    node = _cli_build_slots()
    with _namespace_share(namespace) as share:
        async with AsyncExitStack() as held:
            limit = f"namespace {namespace} is at its {int(share.total_tokens)}-build limit"
            try:
                with anyio.fail_after(wait):
                    await held.enter_async_context(share)
                    limit = f"the node is at its {int(node.total_tokens)}-build limit"
                    await held.enter_async_context(node)
            except TimeoutError as e:
                raise BuildError(f"{waiting_for}: no free build slot after {wait}s, {limit}") from e
            yield


def _composefs_build_slots() -> anyio.CapacityLimiter:
    """At most `NODE_COMPOSEFS_BUILDS` composefs image builds run at once. The
    composefs expression is node-written and every mount needs it, so it gets a
    pool apart from the tenant one: a tenant fan-out that fills
    `_cli_build_slots` cannot then block an unrelated mount's image build, and
    a storePath mount never waits on a tenant build (nixidae/security#36)."""
    global _composefs_slots  # noqa: PLW0603 -- one limiter per process, made on first use inside the loop
    if _composefs_slots is None:
        _composefs_slots = anyio.CapacityLimiter(NODE_COMPOSEFS_BUILDS)
    return _composefs_slots


@asynccontextmanager
async def composefs_turn(waiting_for: str, wait: float) -> AsyncIterator[None]:
    """A turn for one composefs image build."""
    slots = _composefs_build_slots()
    try:
        with anyio.fail_after(wait):
            await slots.acquire()
    except TimeoutError as e:
        raise BuildError(
            f"{waiting_for}: no free build slot, the node is at its {int(slots.total_tokens)}-build limit"
        ) from e
    try:
        yield
    finally:
        slots.release()


def out_links(out_link: Path, count: int) -> list[Path]:
    """`out_link`, then `out_link-1`, `out_link-2` and on: `nix build`'s names."""
    return [out_link if index == 0 else out_link.with_name(f"{out_link.name}-{index}") for index in range(count)]


async def realise_store_paths(
    rooted: list[tuple[Path, Path]],
    *,
    kind: str,
    error_msg: str,
    timeout: float = NIX_BUILD_TIMEOUT,
) -> None:
    """Make each path valid in the node's store and root it at its link.

    `kind` is a metric label: one of a fixed few words, never a path.
    """
    store = node_store()
    started = time.monotonic()
    try:
        with step("store build"), anyio.fail_after(timeout):
            annotate("nixkube.build.kind", kind)
            annotate("nixkube.build.paths", len(rooted))
            async with _build_slots():
                targets = [await store.parse_derived_path(str(path)) for path, _ in rooted]
                await store.build_paths(targets)
                for path, link in rooted:
                    await store.add_perm_root(await store.parse_store_path(str(path)), str(link))
    except TimeoutError as e:
        NIX_BUILDS.labels(kind=kind, result="timeout").inc()
        raise BuildError(f"{error_msg}: timeout after {timeout}s") from e
    except huggorm.errors.NixError as e:
        NIX_BUILDS.labels(kind=kind, result="error").inc()
        # In the message, not `logs`: NRI reports `str()` of the error alone.
        raise BuildError(f"{error_msg}: {e}") from e
    else:
        NIX_BUILDS.labels(kind=kind, result="ok").inc()
    finally:
        NIX_BUILD_DURATION.labels(kind=kind).observe(time.monotonic() - started)


async def _run_nix_build(
    args: list[str | Path],
    timeout: float,
    timeout_msg: str,
    error_msg: str,
    kind: str,
    turn: AbstractAsyncContextManager[None],
) -> Path:
    """Run `nix build` with given args and translate errors to BuildError.

    `turn` is what this build holds while it runs: `_tenant_turn` for a
    `flakeRef`/`nixExpr`, `composefs_turn` for an image. A cancelled run
    kills and reaps its child, so a turn bounds a process. `kind` says which
    volume attribute asked for this build. It is a metric label, so it is one
    of a fixed few words and never the path itself.
    """
    started = time.monotonic()
    async with AsyncExitStack() as held:
        try:
            await held.enter_async_context(turn)
        except BuildError:
            NIX_BUILDS.labels(kind=kind, result="timeout").inc()
            NIX_BUILD_DURATION.labels(kind=kind).observe(time.monotonic() - started)
            raise
        return await _nix_build(args, timeout, timeout_msg, error_msg, kind, started)


async def _nix_build(
    args: list[str | Path], timeout: float, timeout_msg: str, error_msg: str, kind: str, started: float
) -> Path:
    try:
        result = await try_console("nix", "build", *args, timeout=timeout)
    except CommandTimeoutError as e:
        NIX_BUILDS.labels(kind=kind, result="timeout").inc()
        raise BuildError(timeout_msg, logs=e.combined) from e
    except SubprocessError as e:
        NIX_BUILDS.labels(kind=kind, result="error").inc()
        raise BuildError(error_msg, logs=e.combined) from e
    else:
        NIX_BUILDS.labels(kind=kind, result="ok").inc()
        return Path(result.stdout.splitlines()[0])
    finally:
        NIX_BUILD_DURATION.labels(kind=kind).observe(time.monotonic() - started)


async def build_store_path(
    store_path: str,
    gc_root: Path,
    timeout: float = NIX_BUILD_TIMEOUT,
) -> Path:
    """Fetch a store path and root it at `gc_root/<name>`."""
    await realise_store_paths(
        [(Path(store_path), gc_root / extract_store_name(store_path))],
        kind="store_path",
        error_msg=f"Failed to build store path {store_path}",
        timeout=timeout,
    )
    return Path(store_path)


async def build_flake_ref(
    flake_ref: str,
    gc_root: Path,
    timeout: float = NIX_BUILD_TIMEOUT,
    *,
    namespace: str,
    wait: float = NODE_CLI_BUILD_WAIT,
) -> Path:
    """Build a flake reference for a pod of *namespace* and create a gc root."""
    return await _run_nix_build(
        ["--print-out-paths", "--out-link", gc_root / "flake", *_FENCE, remote_flake_ref(flake_ref)],
        timeout=timeout,
        timeout_msg=f"Build timeout for flake {flake_ref} after {timeout}s",
        error_msg=f"Failed to build flake {flake_ref}",
        kind="flake_ref",
        turn=_tenant_turn(namespace, f"Flake {flake_ref}", wait),
    )


def remote_flake_ref(flake_ref: str) -> str:
    """*flake_ref* as ``nix build`` takes it, or a :class:`BuildError` when it is not on a forge or in the registry.

    ``_FENCE`` holds the inputs of a flake, and not the reference itself: Nix fetches that one, and writes its lock
    file, before it evaluates. Nix reads ``name/../dir`` and ``name?dir=.`` as a directory, so a name of the registry
    goes to it with ``flake:`` in front, which is never a path. See nixidae/security#82.
    """
    if _FORGE_REF.match(flake_ref):
        return flake_ref
    if named := _REGISTRY_REF.fullmatch(flake_ref):
        return f"flake:{named[1]}"
    raise BuildError(
        f"flake reference {flake_ref!r} is refused: it must begin with {', '.join(f'{forge}:' for forge in _FORGES)}"
        " or be a name of the registry, such as nixpkgs#hello"
    )


def nix_expr_args(expr_dir: Path, out_link: Path) -> list[str | Path]:
    """`nix build` arguments that evaluate a tenant expression behind a fence.

    The eval runs under ``restrict-eval``: it refuses every absolute path
    outside the store, every URI not in ``allowed-uris`` (``file:`` and
    ``path:`` included), and empties ``builtins.getEnv``. A tenant expression
    cannot read a node file into its volume. ``-I expr_dir`` makes the one
    expression file readable, nothing beside it. See nixidae/security#34.
    """
    return [
        "--print-out-paths",
        "--out-link",
        out_link,
        *_FENCE,
        "-I",
        expr_dir,
        "--file",
        expr_dir / "expr.nix",
    ]


async def build_nix_expr(
    nix_expr: str,
    gc_root: Path,
    timeout: float = NIX_BUILD_TIMEOUT,
    *,
    namespace: str,
    wait: float = NODE_CLI_BUILD_WAIT,
) -> Path:
    """Build a Nix expression for a pod of *namespace* and create a gc root.

    The expression file sits alone in its own directory, so `-I` on that
    directory allows the fence to read it and nothing beside it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        expr_dir = Path(tmp)
        await anyio.Path(expr_dir / "expr.nix").write_text(nix_expr)
        return await _run_nix_build(
            nix_expr_args(expr_dir, gc_root / "expr"),
            timeout=timeout,
            timeout_msg=f"Build timeout for Nix expression after {timeout}s",
            error_msg=(
                "Failed to build Nix expression. It evaluates under restrict-eval, which "
                "refuses a node file and a plain https fetch; fetch nixpkgs with a "
                'flake-style forge reference such as fetchTree { type = "github"; ... }'
            ),
            kind="nix_expr",
            turn=_tenant_turn(namespace, "Nix expression", wait),
        )


async def fetch_packages(package_paths: set[Path], gc_root: Path) -> None:
    """Fetch store paths into the node's store, rooted at `gc_root/build`,
    `build-1` and on. Sorted, so a volume's links do not depend on set order."""
    if not package_paths:
        return
    await anyio.Path(gc_root).mkdir(parents=True, exist_ok=True)
    paths = sorted(package_paths)
    await realise_store_paths(
        list(zip(paths, out_links(gc_root / "build", len(paths)), strict=True)),
        kind="packages",
        error_msg=f"Failed to fetch {len(paths)} packages",
    )
    logger.debug("fetched_packages", count=len(paths))


async def build_pod_packages(pod: Pod, gc_root: Path) -> set[Path]:
    """Extract and fetch packages referenced in the pod spec."""
    pod_store_paths = extract_store_paths(pod.raw)
    await fetch_packages(pod_store_paths, gc_root)
    return pod_store_paths


def _refuse_option_like(kind: str, value: str) -> None:
    """Refuse a tenant build input that begins with ``-``.

    *store_path* and *flake_ref* become positional arguments of ``nix``, where a
    value that begins with ``-`` is read as an option rather than a target. See
    nixidae/security#33.
    """
    if value.startswith("-"):
        raise BuildError(f"{kind} {value!r} must not begin with '-'")


async def build_primary_package(
    store_path: str | None,
    flake_ref: str | None,
    nix_expr: str | None,
    gc_root: Path,
    *,
    namespace: str,
) -> Path | None:
    """
    Build the primary package of a pod of *namespace* from various sources.

    The first of *store_path*, *flake_ref* and *nix_expr* that is set wins, as
    ``docs/guides/csi.md`` says. A build that fails tries no other.
    """
    if store_path is not None:
        _refuse_option_like("store path", store_path)
        logger.debug("building_store_path", store_path=store_path)
        return await build_store_path(store_path, gc_root)

    if flake_ref is not None:
        _refuse_option_like("flake reference", flake_ref)
        logger.debug("building_flake_ref", flake_ref=flake_ref)
        return await build_flake_ref(flake_ref, gc_root, namespace=namespace)

    if nix_expr is not None:
        logger.debug("building_nix_expr", nix_expr=nix_expr)
        return await build_nix_expr(nix_expr, gc_root, namespace=namespace)

    return None
