# SPDX-License-Identifier: Apache-2.0
"""pynixd keeps the store paths that `PynixdGCRoot` objects name. nixidae/nixidae#1223.

- a path that an object names is not deleted, beside one that is not in the store yet. One that no object names is
- the missing path is held once it comes, and the status says so with no change of the object
- an object of a namespace that does not count holds nothing, and its status says why
- what changed while central was down counts from its first collection: a path that an object names since stays, and the
  path of an object that went does not
- the API server refuses what is no store path, and server-side apply of the spec leaves the status
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any, Final

from kr8s import NotFoundError, ServerError
from kr8s.asyncio.objects import Namespace, Pod, StatefulSet, new_class
from nixkube_uml import NAMESPACE, cluster, raw, wait_for_pynixd
from vivarium_k8s import until
from vivarium_runner import Machine, MachineError, Machines

if TYPE_CHECKING:
    import kr8s.asyncio

PynixdGCRoot: Final = new_class(
    "PynixdGCRoot", version="nixkube.nixidae.org/v1alpha1", namespaced=True, plural="pynixdgcroots"
)
COUNTS: Final = "gc-roots"
"""`nix/uml/manifest.nix` names it in `gcRoots.namespaces`."""
OUTSIDE: Final = "gc-roots-outside"
STATUS_SECONDS: Final = 60
NIX: Final = ("env", "NIX_REMOTE=unix:///run/pynixd/pynixd.sock")
"""Root's way into central: a trusted client."""


async def _central(api: kr8s.asyncio.Api) -> Pod:
    return await Pod.get("pynixd-0", namespace=NAMESPACE, api=api)


async def _nix(api: kr8s.asyncio.Api, *command: str) -> tuple[int, str, str]:
    done = await (await _central(api)).exec([*NIX, *command], container="pynixd", check=False)
    return done.returncode, done.stdout.decode().strip(), done.stderr.decode()


async def _add(api: kr8s.asyncio.Api, name: str) -> str:
    """Put a small file of its own into central's store; no reference, and no root."""
    code, out, err = await _nix(
        api, "nix-instantiate", "--eval", "--raw", "--read-write-mode", "--expr", f'builtins.toFile "{name}" "{name}"'
    )
    if code != 0:
        raise MachineError(f"[cp] central took no {name}:\n{err}")
    return out


async def _goes(api: kr8s.asyncio.Api, path: str) -> tuple[bool, str]:
    """Whether central deletes *path* for a client that asks; each time the client is a new one."""
    code, out, err = await _nix(api, "nix-store", "--delete", path)
    return code == 0, out + err


async def _apply(api: kr8s.asyncio.Api, name: str, *paths: str, namespace: str = COUNTS) -> None:
    metadata = {"name": name, "namespace": namespace}
    root = PynixdGCRoot({"metadata": metadata, "spec": {"storePaths": list(paths)}}, api=api)
    await root.apply(server_side=True, field_manager="writer")


async def _status(
    api: kr8s.asyncio.Api, cp: Machine, name: str, reason: str, namespace: str = COUNTS
) -> dict[str, Any]:  # Any: an object's status as JSON
    async def says() -> tuple[bool, dict[str, Any]]:
        found = raw(await PynixdGCRoot.get(name, namespace=namespace, api=api))
        status: dict[str, Any] = found.get("status") or {}
        current = [
            condition["reason"]
            for condition in status.get("conditions") or ()
            if condition["observedGeneration"] == found["metadata"]["generation"]
        ]
        return current == [reason], status

    return await until(f"{namespace}/{name} says {reason}", says, STATUS_SECONDS, cp)


async def _scale(api: kr8s.asyncio.Api, cp: Machine, replicas: int) -> None:
    central = await StatefulSet.get("pynixd", namespace=NAMESPACE, api=api)
    await central.scale(replicas)
    if replicas:
        await wait_for_pynixd(api, cp)
        return

    async def gone() -> tuple[bool, str]:
        try:
            await _central(api)
        except NotFoundError:
            return True, "gone"
        return False, "pynixd-0 is there"

    await until("central to stop", gone, 120, cp)


async def test(vms: Machines) -> None:
    cp = vms["cp"]
    api = await cluster(vms)
    for name in (COUNTS, OUTSIDE):
        await Namespace({"metadata": {"name": name}}, api=api).apply(server_side=True, field_manager="writer")
    run = secrets.token_hex(3)

    current, dead = await _add(api, f"current-{run}"), await _add(api, f"dead-{run}")
    following = await _add(api, f"following-{run}")
    gone, said = await _goes(api, following)
    if not gone:
        raise MachineError(f"[cp] a path that nothing names stays, so this phase proves nothing:\n{said}")

    await _apply(api, "person", current, following)
    status = await _status(api, cp, "person", "PathsMissing")
    if status["missing"] != [following]:
        raise MachineError(f"[cp] missing is {status['missing']}, not the path that is not here: {following}")
    await _keeps(api, current)
    if await _add(api, f"following-{run}") != following:
        raise MachineError("[cp] the same file has another path")
    await _status(api, cp, "person", "Rooted")
    await _keeps(api, following)

    await _apply(api, "person", dead, namespace=OUTSIDE)
    await _status(api, cp, "person", "NamespaceNotAllowed", OUTSIDE)
    gone, said = await _goes(api, dead)
    if not gone:
        raise MachineError(f"[cp] an object of a namespace that does not count holds {dead}:\n{said}")

    later = await _add(api, f"later-{run}")
    await _apply(api, "leaves", await _add(api, f"leaves-{run}"))
    (leaves,) = raw(await PynixdGCRoot.get("leaves", namespace=COUNTS, api=api))["spec"]["storePaths"]
    await _status(api, cp, "leaves", "Rooted")
    await _keeps(api, leaves)
    await _scale(api, cp, 0)
    await _apply(api, "arrives", later)
    await (await PynixdGCRoot.get("leaves", namespace=COUNTS, api=api)).delete()
    await _scale(api, cp, 1)

    async def collects() -> tuple[bool, str]:
        gone, said = await _goes(api, leaves)
        return gone, said

    # The first answers say that it waits for the objects, or the path went with the first one.
    await until("central to collect again", collects, 120, cp)
    for path in (later, current, following):
        await _keeps(api, path)
    await _status(api, cp, "arrives", "Rooted")

    for bad in (f"{current}/bin", "/nix/store/short-name", f"/nix/store/{'e' * 32}-letter", "/etc/passwd"):
        try:
            await _apply(api, "bad", bad)
        except ServerError as error:
            print(f"[nixkube] the API server refuses {bad}: {error}", flush=True)
        else:
            raise MachineError(f"[cp] the API server took {bad}")
    before = await _status(api, cp, "person", "Rooted")
    await _apply(api, "person", current, following)
    after = await _status(api, cp, "person", "Rooted")
    if before != after:
        raise MachineError(f"[cp] an apply of the same spec changed the status from {before} to {after}")
    for name, namespace in (("person", COUNTS), ("arrives", COUNTS), ("person", OUTSIDE)):
        await (await PynixdGCRoot.get(name, namespace=namespace, api=api)).delete()


async def _keeps(api: kr8s.asyncio.Api, path: str) -> None:
    gone, said = await _goes(api, path)
    if gone:
        raise MachineError(f"[cp] central deleted {path}, which an object names:\n{said}")
    if "alive" not in said and "GC root" not in said and "in use" not in said:
        raise MachineError(f"[cp] central keeps {path} for another reason:\n{said}")
    print(f"[nixkube] central keeps {path}: {said.strip().splitlines()[-1]}", flush=True)
