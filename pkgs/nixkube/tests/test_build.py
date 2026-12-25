# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import os
import socket
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from prometheus_client import REGISTRY

from src.csi import composefs
from src.errors import BuildError
from src.nix import build, build_primary_package, build_store_path, fetch_packages, open_node_store
from src.nix.build import TENANT_ALLOWED_URIS, nix_expr_args, out_links, remote_flake_ref
from src.subprocessing import SubprocessResult
from src.tracing import TRACER

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import huggorm
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

# The node's store is a chroot store under the test's directory: Nix's own
# client and store, no daemon. Substitution from pynixd is the guest test's.
pytestmark = pytest.mark.anyio

ABSENT = Path("/nix/store/" + "0" * 32 + "-absent")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[huggorm.AsyncStore]:
    async with open_node_store(str(tmp_path / "store")) as opened:
        yield opened


async def _add(store: huggorm.AsyncStore, *names: str) -> list[Path]:
    return [Path(await store.print_store_path(await store.add_to_store(n, n.encode()))) for n in names]


def _auto_roots(store_root: Path) -> set[str]:
    return {link.readlink().as_posix() for link in (store_root / "nix/var/nix/gcroots/auto").iterdir()}


def _builds(kind: str, result: str) -> float:
    return REGISTRY.get_sample_value("nixkube_nix_builds_total", {"kind": kind, "result": result}) or 0.0


def test_links_are_named_as_nix_build_names_them() -> None:
    assert out_links(Path("/r/build"), 3) == [Path("/r/build"), Path("/r/build-1"), Path("/r/build-2")]


async def test_each_package_is_rooted_in_sorted_order(tmp_path: Path, store: huggorm.AsyncStore) -> None:
    b, a = await _add(store, "b", "a")
    first, second = sorted([a, b])
    gc_root = tmp_path / "gcroots/volume"

    await fetch_packages({b, a}, gc_root)

    assert (gc_root / "build").readlink() == first
    assert (gc_root / "build-1").readlink() == second
    # Through `addPermRoot`, as `nix build --out-link` did: an indirect root per link.
    assert {(gc_root / "build").as_posix(), (gc_root / "build-1").as_posix()} <= _auto_roots(tmp_path / "store")


async def test_a_store_path_is_rooted_by_its_name(tmp_path: Path, store: huggorm.AsyncStore) -> None:
    [path] = await _add(store, "primary")
    gc_root = tmp_path / "gcroots/volume"
    gc_root.mkdir(parents=True)

    assert await build_store_path(str(path), gc_root) == path
    assert (gc_root / path.name).readlink() == path


async def test_a_path_nothing_can_substitute_fails_the_build(tmp_path: Path, store: huggorm.AsyncStore) -> None:
    await _add(store, "present")
    gc_root = tmp_path / "gcroots/volume"
    before = _builds("packages", "error")

    with pytest.raises(BuildError, match=r"Failed to fetch 1 packages: .+"):
        await fetch_packages({ABSENT}, gc_root)

    assert _builds("packages", "error") == before + 1
    assert not (gc_root / "build").is_symlink()


CAP = int(os.environ.get("TEST_BUILD_CAP", "2"))


async def test_builds_leave_the_pool_threads_for_other_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Six builds hang on a server that never answers. Under the cap they
    hold two of huggorm's four default threads, and a store call answers.
    `TEST_BUILD_CAP=6` lifts the cap: they hold all four, and the call
    hangs past its cancel (nixidae/nixidae#1672)."""
    monkeypatch.setattr(build, "_slots", anyio.CapacityLimiter(CAP))
    unaccepted = tmp_path / "unaccepted.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(unaccepted))
    server.listen(32)

    async def publish(index: int) -> None:
        async with open_node_store(f"unix://{unaccepted}"):
            await fetch_packages({ABSENT}, tmp_path / f"gcroots/{index}")

    try:
        async with anyio.create_task_group() as tg:
            for index in range(6):
                tg.start_soon(publish, index)
            await anyio.sleep(0.5)
            with anyio.move_on_after(3) as scope:
                async with open_node_store(str(tmp_path / "store")) as store:
                    await store.get_version()
            assert not scope.cancelled_caught, "a store call waited behind the builds"
            tg.cancel_scope.cancel()
    finally:
        server.close()


class TestConcurrentBuildCap:
    """`flakeRef` and `nixExpr` build through one `nix build` evaluator
    subprocess each, with no memory limit on the node pod. `_cli_build_slots`
    bounds them, so a tenant fanning out pods with distinct expressions cannot
    run unbounded evaluators and starve the node. composefs images build
    through a pool of their own, so a tenant fan-out never blocks an unrelated
    mount's image or a storePath mount (nixidae/security#36)."""

    async def test_distinct_builds_do_not_exceed_the_cap(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cap = 3
        monkeypatch.setattr(build, "_cli_slots", anyio.CapacityLimiter(cap))
        live = 0
        peak = 0
        release = anyio.Event()

        async def fake_build(*_args: object, **_kwargs: object) -> SubprocessResult:
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            try:
                await release.wait()
            finally:
                live -= 1
            return SubprocessResult(0, "/nix/store/" + "0" * 32 + "-x", "", "", 0.0)

        monkeypatch.setattr(build, "try_console", fake_build)

        async with anyio.create_task_group() as tg:
            for index in range(cap * 2):
                # One namespace each, so only the node's limit applies.
                package = partial(build_primary_package, namespace=f"tenant-{index}")
                # Distinct values so the per-input lock never dedups them;
                # mix flakeRef and nixExpr, both of which reach _run_nix_build.
                if index % 2 == 0:
                    tg.start_soon(package, None, f"flake#{index}", None, tmp_path / f"gc{index}")
                else:
                    tg.start_soon(package, None, None, f"expr{index}", tmp_path / f"gc{index}")
            await anyio.wait_all_tasks_blocked()
            # The cap is full and the rest wait their turn, not run beside them.
            assert peak == cap
            assert live == cap
            release.set()

        assert peak == cap

    async def test_a_build_that_never_gets_a_slot_times_out(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A build that cannot acquire a slot within its timeout fails with a
        clear message, not a build error that never ran."""
        monkeypatch.setattr(build, "_cli_slots", anyio.CapacityLimiter(1))
        held = anyio.Event()

        async def hang(*_args: object, **_kwargs: object) -> SubprocessResult:
            held.set()
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        monkeypatch.setattr(build, "try_console", hang)

        async with anyio.create_task_group() as tg:
            tg.start_soon(partial(build_primary_package, namespace="a"), None, "flake#held", None, tmp_path / "held")
            await held.wait()
            with pytest.raises(BuildError, match="no free build slot"):
                await build.build_flake_ref("flake#queued", tmp_path / "queued", namespace="b", wait=0.05)
            tg.cancel_scope.cancel()

    async def test_a_namespace_leaves_turns_to_the_others(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A namespace with more pods than the node has turns runs its share. Another namespace's build starts at
        once, and the first one's queue is served as its own builds end (nixidae/security#66)."""
        monkeypatch.setattr(build, "_cli_slots", anyio.CapacityLimiter(4))
        monkeypatch.setattr(build, "NODE_CLI_BUILDS_PER_NAMESPACE", 2)
        running: list[str] = []
        release = anyio.Event()

        async def fake_build(*args: object, **_kwargs: object) -> SubprocessResult:
            running.append(str(args[-1]))
            await release.wait()
            return SubprocessResult(0, "/nix/store/" + "0" * 32 + "-x", "", "", 0.0)

        monkeypatch.setattr(build, "try_console", fake_build)
        async with anyio.create_task_group() as tg:
            crowd = partial(build_primary_package, namespace="crowd")
            for index in range(6):
                tg.start_soon(crowd, None, f"crowd#{index}", None, tmp_path / f"crowd{index}")
            await anyio.wait_all_tasks_blocked()
            assert len(running) == 2
            with pytest.raises(BuildError, match="namespace crowd is at its 2-build limit"):
                await build.build_flake_ref("crowd#late", tmp_path / "late", namespace="crowd", wait=0.05)
            tg.start_soon(partial(build_primary_package, namespace="other"), None, "other#0", None, tmp_path / "other")
            await anyio.wait_all_tasks_blocked()
            assert running[-1] == "flake:other#0"
            release.set()
        assert len(running) == 7
        assert not build._shares, "a namespace's share outlived its builds"

    async def test_a_composefs_build_proceeds_while_tenant_slots_are_full(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """composefs holds a pool apart from the tenant one. With the tenant
        pool full of hung builds, a composefs image still builds, so a
        storePath mount (which needs its image) never waits on a tenant build.
        Drives the real `composefs.build_image`, so it pins the wiring (which
        pool that call passes), not only that two pools are independent. A
        shared pool would queue the image and `fail_after` would fire."""
        monkeypatch.setattr(build, "_cli_slots", anyio.CapacityLimiter(1))
        monkeypatch.setattr(build, "_composefs_slots", anyio.CapacityLimiter(1))
        # `tools()` reads these; the build itself is faked, so any path serves.
        for var in ("NIXKUBE_PACKAGE", "NIXKUBE_COMPOSEFS", "NIXKUBE_NIX"):
            monkeypatch.setenv(var, str(tmp_path / var.lower()))
        image = "/nix/store/" + "0" * 32 + "-img"
        tenant_running = anyio.Event()

        async def fake(*args: object, **_kwargs: object) -> SubprocessResult:
            # The composefs image build names the derivation `nixkube-composefs`.
            if any("nixkube-composefs" in str(arg) for arg in args):
                return SubprocessResult(0, image, "", "", 0.0)
            tenant_running.set()
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        monkeypatch.setattr(build, "try_console", fake)

        async with anyio.create_task_group() as tg:
            tg.start_soon(partial(build_primary_package, namespace="a"), None, "flake#held", None, tmp_path / "held")
            await tenant_running.wait()
            with anyio.fail_after(2):
                out = await composefs.build_image({Path("/nix/store/" + "1" * 32 + "-root")}, None, tmp_path / "img")
            assert out == Path(image)
            tg.cancel_scope.cancel()


class TestOptionInjection:
    """A tenant build input that begins with '-' is read by nix as an option, not a target.
    `build_primary_package` refuses it before any nix runs (nixidae/security#33).

    Without the guard, `flakeRef: "--option sandbox false"` or `storePath: "--impure"` reached
    the `nix build` argv and ran with the node daemon's identity.
    """

    async def test_an_option_like_flake_ref_is_refused(self) -> None:
        with pytest.raises(BuildError, match="must not begin with '-'"):
            await build_primary_package(None, "--option sandbox false", None, Path("/tmp/gc"), namespace="a")

    async def test_an_option_like_store_path_is_refused(self) -> None:
        with pytest.raises(BuildError, match="must not begin with '-'"):
            await build_primary_package("--impure", None, None, Path("/tmp/gc"), namespace="a")

    async def test_a_leading_dash_short_option_is_refused(self) -> None:
        with pytest.raises(BuildError, match="must not begin with '-'"):
            await build_primary_package(None, "-I", None, Path("/tmp/gc"), namespace="a")

    async def test_no_primary_source_is_allowed(self) -> None:
        assert await build_primary_package(None, None, None, Path("/tmp/gc"), namespace="a") is None


def _pairs(args: list[str | Path]) -> set[tuple[str, str]]:
    """The `--option name value` pairs in a nix argv."""
    text = [str(a) for a in args]
    return {(text[i + 1], text[i + 2]) for i, a in enumerate(text) if a == "--option" and i + 2 < len(text)}


class TestNixExprFence:
    """`nix_expr_args` evaluates a tenant expression under `restrict-eval`, so it
    cannot read a node file into its volume (nixidae/security#34)."""

    def test_restrict_eval_is_on(self) -> None:
        assert ("restrict-eval", "true") in _pairs(nix_expr_args(Path("/d"), Path("/r/expr")))

    def test_only_forge_uris_are_allowed(self) -> None:
        allowed = dict(_pairs(nix_expr_args(Path("/d"), Path("/r/expr"))))["allowed-uris"]
        assert allowed == TENANT_ALLOWED_URIS
        # No local-read scheme reopens the vector.
        assert "file:" not in allowed
        assert "path:" not in allowed

    def test_only_the_expr_file_directory_is_on_the_search_path(self) -> None:
        args = [str(a) for a in nix_expr_args(Path("/d"), Path("/r/expr"))]
        assert args[args.index("-I") + 1] == "/d"
        assert args[args.index("--file") + 1] == "/d/expr.nix"


class TestFlakeFence:
    """A tenant flake comes from a forge or the registry, and so does each of its inputs (nixidae/security#82)."""

    @pytest.mark.parametrize(
        ("given", "used"),
        [
            ("github:nixos/nixpkgs/nixos-unstable#hello", "github:nixos/nixpkgs/nixos-unstable#hello"),
            ("gitlab:o/r?dir=sub#a", "gitlab:o/r?dir=sub#a"),
            ("sourcehut:~o/r", "sourcehut:~o/r"),
            ("nixpkgs#hello", "flake:nixpkgs#hello"),
            ("flake:nixpkgs#hello", "flake:nixpkgs#hello"),
            ("nixpkgs/nixos-26.05#hello", "flake:nixpkgs/nixos-26.05#hello"),
        ],
    )
    def test_a_remote_flake_is_taken(self, given: str, used: str) -> None:
        assert remote_flake_ref(given) == used

    @pytest.mark.parametrize(
        "local",
        [
            "path:/etc/nix-key",
            "/etc/nix-key",
            "./flake",
            ".",
            "..#a",
            "",
            "#a",
            "git+file:///host/repo",
            "file:///host/a.tar.gz",
            "tarball+file:///host/a.tar.gz",
            "PATH:/etc/nix-key",
            # Nix reads these three as directories.
            "name/../../etc/nix-key",
            "name/..#a",
            "name?dir=.#a",
            "nixpkgs\n/etc/nix-key",
            " path:/etc/nix-key",
        ],
    )
    async def test_a_flake_of_the_node_is_refused_and_nix_does_not_run(
        self, local: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def never(*args: object, **_kwargs: object) -> SubprocessResult:
            raise AssertionError(f"nix ran: {args}")

        monkeypatch.setattr(build, "try_console", never)
        with pytest.raises(BuildError, match="is refused"):
            await build_primary_package(None, local, None, tmp_path, namespace="a")

    async def test_the_inputs_of_a_flake_are_behind_the_fence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ran: list[str | Path] = []

        async def fake(*args: str | Path, **_kwargs: object) -> SubprocessResult:
            ran.extend(args)
            return SubprocessResult(0, "/nix/store/x", "", "", 0.0)

        monkeypatch.setattr(build, "try_console", fake)
        await build_primary_package(None, "nixpkgs#hello", None, tmp_path, namespace="a")
        assert {("restrict-eval", "true"), ("allowed-uris", TENANT_ALLOWED_URIS)} <= _pairs(ran)
        assert ran[-1] == "flake:nixpkgs#hello"


async def test_the_build_is_a_span_of_the_publish(
    tmp_path: Path, store: huggorm.AsyncStore, spans: InMemorySpanExporter
) -> None:
    paths = await _add(store, "a", "b")
    with TRACER.start_as_current_span("NodePublishVolume"):
        await fetch_packages(set(paths), tmp_path / "gcroots/volume")

    finished = {span.name: span for span in spans.get_finished_spans()}
    build, publish = finished["store build"], finished["NodePublishVolume"]
    assert build.parent is not None and build.parent.span_id == publish.context.span_id
    assert build.attributes == {"nixkube.build.kind": "packages", "nixkube.build.paths": 2}
