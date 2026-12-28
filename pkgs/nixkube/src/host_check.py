# SPDX-License-Identifier: Apache-2.0

"""`nixkube-host-check`: the first init container of both node DaemonSets
when `nixkube.hostStore.enable` is on. Issue #25.

A DaemonSet selects nodes by label, and whether a host runs NixOS is not a
label. This sets one: `nixkube/host=nixos` on a node whose host has
/etc/NIXOS, the file NixOS activation writes.

- `--mode separate`, the DaemonSet with its own store: on a NixOS host,
  label the Node and wait. The DaemonSet excludes the label, so its
  controller deletes this pod, and the host-store DaemonSet takes the node.
  Nothing after this container runs, so the separate store is never filled.
- `--mode host`, the DaemonSet that mounts the host's /nix: on a host that
  is not NixOS, remove the label and wait, the same way round.

With `--builder-start-id`, `--mode host` also sets `nixkube/host-builder=true`,
which a node builder on the host's store needs. The host's Nix and the builder
lock the same slots of user ids, and count each slot's ids from their own
`start-id`. With two values, two builds can get the same ids, so the node gets
no such builder; nor when the host's value cannot be read. A different
`id-count` changes only how many slots a side uses. nixidae/nixidae#2341.

Otherwise it exits 0 and the pod starts. The wait ends at SIGTERM with 0,
because the pod is being deleted, not failing.

A leaf: kr8s and anyio, nothing from the daemon, so it starts in the time
an init container should take.
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from enum import StrEnum
from pathlib import Path
from typing import Final

import anyio
import anyio.to_thread
import kr8s.asyncio

from .host_nix_conf import HostConfigError, start_id

HOST_LABEL: Final = "nixkube/host"
NIXOS: Final = "nixos"
BUILDER_LABEL: Final = "nixkube/host-builder"


class Mode(StrEnum):
    SEPARATE = "separate"
    HOST = "host"


def is_nixos(host_root: Path) -> bool:
    return (host_root / "etc/NIXOS").exists()


def label_change(mode: Mode, nixos: bool) -> dict[str, str | None] | None:
    """The label change that moves this node to the other DaemonSet, or
    None when this pod belongs here. `None` as a value removes the label."""
    if mode is Mode.SEPARATE and nixos:
        return {HOST_LABEL: NIXOS}
    if mode is Mode.HOST and not nixos:
        return {HOST_LABEL: None}
    return None


def builder_refusal(host_root: Path, builder_start_id: int) -> str | None:
    """Why a node builder may not build into this host's store, or None."""
    try:
        host = start_id(host_root)
    except HostConfigError as error:
        return f"the start-id of the host's Nix is not known: {error}"
    if host != builder_start_id:
        return (
            f"the host's Nix has start-id {host} and the node builder {builder_start_id};"
            " set the host's value in nixkube.pynixd.builder.nixConfig.settings"
        )
    return None


async def label_builder(host_root: Path, builder_start_id: int, node_name: str) -> None:
    refusal = await anyio.to_thread.run_sync(builder_refusal, host_root, builder_start_id)
    node = await kr8s.asyncio.objects.Node.get(node_name)
    if refusal is None:
        await node.label({BUILDER_LABEL: "true"})
        return
    if BUILDER_LABEL in node.labels:
        await node.label(f"{BUILDER_LABEL}-")
    print(f"nixkube-host-check: no node builder on {node_name}: {refusal}", flush=True)


async def check(mode: Mode, host_root: Path, node_name: str, builder_start_id: int | None = None) -> int:
    nixos = await anyio.to_thread.run_sync(is_nixos, host_root)
    change = label_change(mode, nixos)
    if change is None:
        if mode is Mode.HOST and builder_start_id is not None:
            await label_builder(host_root, builder_start_id, node_name)
        print(
            f"nixkube-host-check: {node_name} belongs to the {mode} DaemonSet",
            flush=True,
        )
        return 0
    node = await kr8s.asyncio.objects.Node.get(node_name)
    ((key, value),) = change.items()
    if value is None:
        await node.label(f"{key}-")
    else:
        await node.label({key: value})
    print(
        f"nixkube-host-check: {node_name} {'is' if nixos else 'is not'} NixOS;"
        f" set {change} and wait for the other DaemonSet to take the node",
        flush=True,
    )
    with anyio.open_signal_receiver(signal.SIGTERM, signal.SIGINT) as signals:
        async for _ in signals:
            return 0
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nixkube-host-check", description=__doc__)
    parser.add_argument("--mode", type=Mode, choices=list(Mode), required=True)
    parser.add_argument(
        "--host-root",
        type=Path,
        default=Path(os.environ.get("HOST_ROOT", "/host")),
        help="where the host's / is mounted",
    )
    parser.add_argument(
        "--builder-start-id",
        type=int,
        help="the start-id of the node builder that builds into the host's store",
    )
    args = parser.parse_args(argv)
    node_name = os.environ.get("KUBE_NODE_NAME")
    if not node_name:
        print("nixkube-host-check: KUBE_NODE_NAME is unset", file=sys.stderr)
        return 2
    return anyio.run(check, args.mode, args.host_root, node_name, args.builder_start_id)


if __name__ == "__main__":
    sys.exit(main())
