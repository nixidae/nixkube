# SPDX-License-Identifier: Apache-2.0

import json
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Unpack, cast

import pytest
import structlog
from anyio.abc import TaskGroup
from kr8s.asyncio.objects import APIObject, Node

from src.kube_docs import ContainerStatus, NodeEntry, ObjectMeta, PodDoc
from src.nixos_rollout import (
    BUILD_RETRY_MAX_SECONDS,
    BUILD_RETRY_SECONDS,
    GROUP,
    MIRROR,
    NODE_BUILDS,
    REBOOT_MESSAGE,
    STORE_RETRY_MAX_SECONDS,
    STORE_RETRY_SECONDS,
    Action,
    Build,
    Controller,
    NodePhase,
    Phase,
    build_argv,
    build_entries,
    build_retry_due,
    builds_left,
    conflicts_of,
    cordoned_by_halt,
    evictable,
    git_env,
    job_name,
    plan,
    rollout_phase,
    selects,
    source_copy_argv,
    store_retry_delay,
    termination_message,
)

A = "/nix/store/" + "a" * 32 + "-nixos-system-a"
B = "/nix/store/" + "b" * 32 + "-nixos-system-b"


def test_selects() -> None:
    labels = {"role": "worker", "zone": "x"}
    assert selects({}, labels)
    assert selects({"matchLabels": {"role": "worker"}}, labels)
    assert not selects({"matchLabels": {"role": "cp"}}, labels)
    assert selects(
        {"matchExpressions": [{"key": "zone", "operator": "In", "values": ["x", "y"]}]},
        labels,
    )
    assert not selects(
        {"matchExpressions": [{"key": "zone", "operator": "NotIn", "values": ["x"]}]},
        labels,
    )
    assert selects({"matchExpressions": [{"key": "gpu", "operator": "DoesNotExist"}]}, labels)
    assert not selects({"matchExpressions": [{"key": "gpu", "operator": "Exists"}]}, labels)


def test_job_name_is_stable_and_short() -> None:
    name = job_name("r", "n" * 253, Action.SWITCH, A, 1)
    assert name == job_name("r", "n" * 253, Action.SWITCH, A, 1)
    assert name != job_name("r", "n" * 253, Action.SWITCH, A, 2)
    assert len(name) <= 63


def test_plan_new_node_is_pending() -> None:
    out = plan({}, {"n1": A}, ["n1", "n2"], set(), 1)
    assert out == {"n1": {"phase": NodePhase.PENDING, "target": A}}


def test_plan_done_stays_until_target_moves() -> None:
    done: dict[str, NodeEntry] = {"n1": {"phase": "Done", "target": A, "current": A}}
    assert plan(done, {"n1": A}, ["n1"], set(), 2) == done
    out = plan(done, {"n1": B}, ["n1"], set(), 2)
    assert out["n1"] == {"phase": NodePhase.PENDING, "target": B, "current": A}


def test_plan_a_rebuild_to_the_running_system_switches_nothing() -> None:
    building: dict[str, NodeEntry] = {"n1": {"phase": NodePhase.BUILDING, "current": A}}
    out = plan(building, {"n1": A}, ["n1"], set(), 5)
    assert out["n1"] == {"phase": NodePhase.DONE, "target": A, "current": A, "generation": 5}
    # Drained by the controller: only the switch path uncordons it.
    drained: dict[str, NodeEntry] = {"n1": {"phase": NodePhase.BUILDING, "current": A, "drained": True}}
    assert plan(drained, {"n1": A}, ["n1"], set(), 5)["n1"]["phase"] == NodePhase.PENDING
    assert plan(building, {"n1": B}, ["n1"], set(), 5)["n1"]["phase"] == NodePhase.PENDING


def test_plan_keeps_in_flight_even_when_deselected() -> None:
    entries: dict[str, NodeEntry] = {"n1": {"phase": "Confirming", "target": A, "generation": 1}}
    assert plan(entries, {"n1": B}, ["n1"], {"n1"}, 2) == entries
    assert plan(entries, {}, [], set(), 2) == entries


def test_plan_reverted_resumes_on_a_new_generation() -> None:
    entries: dict[str, NodeEntry] = {"n1": {"phase": "Reverted", "target": A, "failedSystem": A, "generation": 3}}
    assert plan(entries, {"n1": A}, ["n1"], set(), 3) == entries
    out = plan(entries, {"n1": A}, ["n1"], set(), 4)
    assert out["n1"]["phase"] == NodePhase.PENDING
    assert out["n1"]["failedSystem"] == A


def test_plan_conflict() -> None:
    out = plan({}, {"n1": A}, ["n1"], {"n1"}, 1)
    assert out["n1"]["phase"] == NodePhase.CONFLICT


def test_a_node_in_flight_in_one_rollout_conflicts_in_another() -> None:
    switching: dict[str, NodeEntry] = {"n1": {"phase": NodePhase.SWITCHING, "target": A, "generation": 1}}
    # rollout a switches n1, then its selector drops n1 and b's takes it.
    conflicts = conflicts_of({"a": [], "b": ["n1"]}, {"a": switching, "b": {}})
    assert conflicts == {"n1"}
    assert plan({}, {"n1": B}, ["n1"], conflicts, 1)["n1"]["phase"] == NodePhase.CONFLICT
    assert plan(switching, {}, [], conflicts, 1) == switching
    done: dict[str, NodeEntry] = {"n1": {"phase": NodePhase.DONE, "target": A}}
    assert conflicts_of({"a": [], "b": ["n1"]}, {"a": done, "b": {}}) == set()
    assert conflicts_of({"a": ["n1"], "b": ["n1"]}, {}) == {"n1"}


def test_rollout_phase() -> None:
    assert rollout_phase({}) == Phase.COMPLETE
    assert rollout_phase({"a": {"phase": "Done"}}) == Phase.COMPLETE
    assert rollout_phase({"a": {"phase": "Done"}, "b": {"phase": "Pending"}}) == Phase.PROGRESSING
    assert rollout_phase({"a": {"phase": "Reverted"}, "b": {"phase": "Switching"}}) == Phase.HALTED


def test_build_failure_halts() -> None:
    assert rollout_phase({"a": {"phase": NodePhase.BUILD_FAILED}}) == Phase.HALTED
    assert rollout_phase({"a": {"phase": NodePhase.BUILDING}}) == Phase.PROGRESSING


def test_build_argv_passes_every_value_as_a_string() -> None:
    labels = {"kubernetes.io/arch": "arm64", "role": "worker"}
    argv = build_argv(
        {"url": "https://x/y.git", "rev": "a" * 40, "attribute": "hosts.all"},
        "n1",
        labels,
        "ssh-ng://nix@pynixd",
    )
    args = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--argstr"}
    assert args == {
        "path": "",
        "url": "https://x/y.git",
        "rev": "a" * 40,
        "attribute": "hosts.all",
        "name": "n1",
        "labels": json.dumps(labels, sort_keys=True),
        "system": "aarch64-linux",
    }
    assert argv[argv.index("--store") + 1] == "ssh-ng://nix@pynixd"
    assert argv[argv.index("--eval-store") + 1] == "auto"
    assert "--impure" in argv


def test_build_argv_takes_a_store_path_source() -> None:
    argv = build_argv({"path": A, "attribute": "hosts.all"}, "n1", {}, "ssh-ng://nix@pynixd")
    args = {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv) if a == "--argstr"}
    assert (args["path"], args["url"], args["rev"]) == (A, "", "")


def argv_eval_store() -> str:
    argv = build_argv({"path": A}, "n1", {}, "ssh-ng://nix@pynixd")
    return argv[argv.index("--eval-store") + 1]


def test_source_copy_argv_fetches_from_pynixd_into_the_pods_store() -> None:
    argv = source_copy_argv(A, "ssh-ng://nix@pynixd")
    assert argv[argv.index("--from") + 1] == "ssh-ng://nix@pynixd"
    assert argv[-1] == A
    # Into the store the build evaluates in, not nix.conf's daemon.
    assert argv[argv.index("--to") + 1] == argv_eval_store()


def test_git_env_basic_auth() -> None:
    url = "https://git.example.invalid/group/repo.git"
    env = git_env("kubernetes.io/basic-auth", {"username": b"u", "password": b"p"}, Path("/x"), url)
    # Scoped to the source: the evaluation fetches other repositories too.
    assert env["GIT_CONFIG_KEY_0"] == f"http.{url}.extraHeader"
    assert env["GIT_CONFIG_VALUE_0"] == "Authorization: Basic dTpw"


def test_git_env_ssh_needs_known_hosts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="known_hosts"):
        git_env("kubernetes.io/ssh-auth", {"ssh-privatekey": b"k"}, tmp_path, "ssh://git@host/repo")
    env = git_env(
        "kubernetes.io/ssh-auth",
        {"ssh-privatekey": b"k", "known_hosts": b"h"},
        tmp_path,
        "ssh://git@host/repo",
    )
    assert (tmp_path / "key").stat().st_mode & 0o777 == 0o600
    assert "StrictHostKeyChecking=yes" in env["GIT_SSH_COMMAND"]


def test_git_env_refuses_other_types(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported"):
        git_env("Opaque", {}, tmp_path, "https://host/repo")


def test_a_restart_keeps_a_reverted_node_while_it_builds() -> None:
    reverted: NodeEntry = {"phase": NodePhase.REVERTED, "target": A, "generation": 2}
    old: dict[str, NodeEntry] = {"a": reverted}
    entries = plan(old, {}, ["a"], set(), 2)
    entries |= build_entries(entries, old, {"a": Build()}, 2)
    assert entries["a"] == reverted
    # The build returns the system that failed: still Reverted.
    assert plan(entries, {"a": A}, ["a"], set(), 2)["a"] == reverted


def test_a_restart_keeps_a_done_node_while_it_builds() -> None:
    done: NodeEntry = {"phase": NodePhase.DONE, "target": A, "current": A, "generation": 2}
    assert build_entries({}, {"a": done}, {"a": Build()}, 2)["a"] == done


def test_a_new_generation_builds_and_a_failed_build_halts() -> None:
    old: dict[str, NodeEntry] = {"a": {"phase": NodePhase.REVERTED, "target": A, "generation": 1}}
    building = build_entries({}, old, {"a": Build()}, 2)
    assert building["a"]["phase"] == NodePhase.BUILDING
    done: dict[str, NodeEntry] = {"a": {"phase": NodePhase.DONE, "target": A, "current": A, "generation": 1}}
    building = build_entries({}, done, {"a": Build()}, 2)
    assert building["a"] == {"phase": NodePhase.BUILDING, "current": A}
    failed = build_entries({}, old, {"a": Build(error="boom")}, 2)
    assert failed["a"]["phase"] == NodePhase.BUILD_FAILED
    assert rollout_phase(failed) == Phase.HALTED


def test_a_drain_evicts_what_kubectl_drain_would() -> None:
    def pod(phase: str = "Running", **meta: Unpack[ObjectMeta]) -> PodDoc:
        return {"metadata": meta, "status": {"phase": phase}}

    assert evictable(pod(name="app"))
    assert not evictable(pod(name="done", phase="Succeeded"))
    assert not evictable(pod(annotations={MIRROR: "x"}))
    assert not evictable(pod(ownerReferences=[{"kind": "DaemonSet"}]))
    assert evictable(pod(ownerReferences=[{"kind": "ReplicaSet"}]))
    assert not evictable(pod(labels={f"{GROUP}/rollout": "host"}))


def test_a_drained_node_waits_for_the_builds_of_its_builder() -> None:
    assert builds_left({}, builder=False) is None
    assert builds_left({NODE_BUILDS: "3"}, builder=False) is None
    assert builds_left({NODE_BUILDS: "0"}, builder=True) is None
    assert "3 builds" in str(builds_left({NODE_BUILDS: "3"}, builder=True))
    # pynixd has not seen the cordon yet: no answer is not "no builds".
    assert builds_left({}, builder=True) is not None


@pytest.mark.anyio
async def test_a_drained_node_restarts_after_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    async def listed(**_: object) -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr("src.nixos_rollout.Pod.list", listed)
    node = Node({"metadata": {"name": "n1", "annotations": {NODE_BUILDS: "3"}}})
    log = structlog.get_logger()

    def controller(node_drain: float) -> Controller:
        return Controller("nixkube", 600, 10, "", 600, 60, node_drain)

    entry: NodeEntry = {"phase": NodePhase.DRAINING}
    assert await controller(600).waits_for_builds("n1", node, entry, log)
    assert "3 builds" in entry["message"]
    began = entry["buildsSince"]
    assert await controller(600).waits_for_builds("n1", node, entry, log)
    assert entry["buildsSince"] == began, "each pass started the time again"
    assert not await controller(600).waits_for_builds("n1", node, {"buildsSince": "2026-01-01T00:00:00Z"}, log)
    assert not await controller(0).waits_for_builds("n1", node, {}, log)


def test_termination_message_reads_the_terminated_container() -> None:
    terminated: ContainerStatus = {"state": {"terminated": {"exitCode": 0, "message": REBOOT_MESSAGE}}}
    assert termination_message({"status": {"containerStatuses": [terminated]}}) == REBOOT_MESSAGE
    switched: ContainerStatus = {"state": {"terminated": {"exitCode": 0}}}
    assert termination_message({"status": {"containerStatuses": [switched]}}) is None
    running: ContainerStatus = {"state": {"running": {}}}
    assert termination_message({"status": {"containerStatuses": [running]}}) is None
    assert termination_message({}) is None


def test_a_failed_drain_halts_until_the_spec_changes() -> None:
    failed: NodeEntry = {
        "phase": NodePhase.DRAIN_FAILED,
        "target": A,
        "generation": 2,
        "drained": True,
    }
    assert rollout_phase({"a": failed}) == Phase.HALTED
    assert plan({"a": failed}, {"a": A}, ["a"], set(), 2)["a"] == failed
    again = plan({"a": failed}, {"a": B}, ["a"], set(), 3)["a"]
    assert again == {"phase": NodePhase.PENDING, "target": B, "drained": True}


def test_store_retry_delay_backs_off_to_a_ceiling() -> None:
    delays = [store_retry_delay(n) for n in range(1, 8)]
    assert delays == sorted(delays)
    assert delays[0] == STORE_RETRY_SECONDS
    assert delays[-1] == STORE_RETRY_MAX_SECONDS


def test_a_waiting_build_stays_building_with_its_reason() -> None:
    entries = build_entries({}, {}, {"a": Build(waiting="waiting for the store")}, 1)
    assert entries["a"] == {"phase": NodePhase.BUILDING, "message": "waiting for the store"}
    assert rollout_phase(entries) == Phase.PROGRESSING


def test_a_failed_build_is_retried_with_a_backoff() -> None:
    assert not build_retry_due(Build(error="fetch failed"), 1e9)
    first = Build(error="fetch failed", failed_at=100.0)
    assert not build_retry_due(first, 100.0 + BUILD_RETRY_SECONDS - 1)
    assert build_retry_due(first, 100.0 + BUILD_RETRY_SECONDS)
    later = Build(error="fetch failed", failed_at=100.0, attempts=3)
    assert not build_retry_due(later, 100.0 + 4 * BUILD_RETRY_SECONDS - 1)
    assert build_retry_due(Build(error="x", failed_at=0.0, attempts=99), BUILD_RETRY_MAX_SECONDS)
    assert not build_retry_due(Build(toplevel=A, failed_at=0.0), 1e9)


class _Tasks:
    def __init__(self) -> None:
        self.started: list[Build] = []

    def start_soon(self, _fn: object, build: Build, *_: object) -> None:
        self.started.append(build)


@pytest.mark.asyncio
async def test_a_build_failed_node_builds_again_without_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1123: a stale token in the source Secret failed the fetch, and the node stayed BuildFailed."""
    clock = [1000.0]
    monkeypatch.setattr("src.nixos_rollout.anyio.current_time", lambda: clock[0])
    controller = Controller("nixkube", 600, 5, "ssh-ng://nix@pynixd", 60, 60)
    tasks = _Tasks()
    controller.tasks = cast(TaskGroup, tasks)
    rollout = cast(
        APIObject, SimpleNamespace(name="r", raw={"metadata": {"uid": "u"}, "spec": {"source": {"path": A}}})
    )
    nodes = {"a": cast(Node, SimpleNamespace(labels={}))}

    _, open_ = controller.systems_from_source(rollout, 1, ["a"], nodes)
    open_["a"].error = "error: fetching git: authentication failed"
    controller.systems_from_source(rollout, 1, ["a"], nodes)
    clock[0] += BUILD_RETRY_SECONDS
    _, open_ = controller.systems_from_source(rollout, 1, ["a"], nodes)
    assert len(tasks.started) == 2
    assert (open_["a"].error, open_["a"].attempts) == (None, 2)


UNREACHABLE = b"ssh: connect to host pynixd port 22: No route to host\n"


class Processes:
    """`anyio.run_process` with scripted answers: each step pops its kind's next one."""

    def __init__(self, **answers: list[tuple[int, bytes]]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    async def __call__(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        kind = "ping" if "info" in argv else "copy" if "copy" in argv else "build"
        self.calls.append(kind)
        code, out = self.answers[kind].pop(0)
        return subprocess.CompletedProcess(argv, code, out if code == 0 else b"", b"" if code == 0 else out)


async def _build(monkeypatch: pytest.MonkeyPatch, processes: Processes, store_wait: float = 60) -> Build:
    monkeypatch.setattr("src.nixos_rollout.anyio.run_process", processes)
    monkeypatch.setattr("src.nixos_rollout.store_retry_delay", lambda failures: 0.0 if store_wait else 1.0)
    controller = Controller("nixkube", 600, 5, "ssh-ng://nix@pynixd", 60, store_wait)
    build = Build()
    await controller.build(build, "r", {"path": A}, "a", {})
    return build


@pytest.mark.asyncio
async def test_an_unreachable_store_is_retried_until_it_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1156: pynixd restarted as the rollout's source changed, and the copy failed."""
    processes = Processes(
        copy=[(1, UNREACHABLE), (0, b"")],
        ping=[(1, UNREACHABLE), (1, UNREACHABLE), (0, b"")],
        build=[(0, f"{B}\n".encode())],
    )
    build = await _build(monkeypatch, processes)
    assert (build.toplevel, build.error, build.waiting) == (B, None, None)
    assert processes.calls == ["copy", "ping", "ping", "ping", "copy", "build"]


@pytest.mark.asyncio
async def test_a_failure_while_the_store_answers_is_a_build_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    processes = Processes(copy=[(0, b"")], build=[(1, b"error: attribute 'a' missing\n")], ping=[(0, b"")])
    build = await _build(monkeypatch, processes)
    assert build.toplevel is None
    assert build.error == "error: attribute 'a' missing\n"
    assert processes.calls == ["copy", "build", "ping"]


@pytest.mark.asyncio
async def test_a_store_that_stays_unreachable_fails_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    processes = Processes(copy=[(1, UNREACHABLE)], ping=[(1, UNREACHABLE)])
    build = await _build(monkeypatch, processes, store_wait=0)
    assert build.toplevel is None
    assert build.error is not None
    assert build.error.startswith("the store ssh-ng://nix@pynixd did not answer for 0 s: ")
    assert build.error.endswith(UNREACHABLE.decode())


def test_reboot_steps_are_in_flight() -> None:
    for phase in (NodePhase.DRAINING, NodePhase.BOOTING, NodePhase.REBOOTING):
        entry: NodeEntry = {"phase": phase, "target": A, "generation": 1}
        assert plan({"a": entry}, {"a": B}, ["a"], set(), 2)["a"] == entry


def test_a_halt_s_own_cordon_is_undone_by_the_next_success() -> None:
    # The DISARMING -> DONE path uncordons only a node whose entry says `drained` (nixidae/nixidae#1121).
    entry: NodeEntry = {"phase": NodePhase.REVERTED}
    assert cordoned_by_halt(entry, unschedulable=False)["drained"] is True
    assert "drained" not in cordoned_by_halt(entry, unschedulable=True)
