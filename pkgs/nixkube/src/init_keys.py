# SPDX-License-Identifier: Apache-2.0

"""``nixkube-init-keys``: the Job that makes the cluster's keys once.

Three objects hold them: the SSH key pair in ``Secret/ssh-key``, its public half for the pods that check it in
``ConfigMap/ssh-dynauth``, and the key that signs store paths in ``Secret/nix-key``. Every node and pynixd trust
them, so each object carries :data:`OWNER_LABEL`. An object with one of these names and no label is from somewhere
else, such as an earlier installation: the Job changes nothing, names it, and exits with :data:`REFUSED`.

The label says where an object came from. It is no defence against a writer of Secrets in this namespace, who can
set it too.
"""

from __future__ import annotations

import base64
import os
import sys
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Final

import anyio
import kr8s.asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from kr8s.asyncio.objects import ConfigMap, Secret

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from kr8s.asyncio import Api

OWNER_LABEL: Final = "nixkube.nixidae.org/keys"
OWNER: Final = "init"

REFUSED: Final = 3
"""The exit code of a refusal. ``kubenix/secret.nix`` ends the Job on it, because a retry gives the same answer."""

SIGNING_KEY_NAME: Final = "nix-cache-1"


class Held(StrEnum):
    """The objects this Job makes, as ``kubectl`` names them."""

    SSH_KEY = "secret/ssh-key"
    SSH_PUBLIC = "configmap/ssh-dynauth"
    NIX_KEY = "secret/nix-key"

    @property
    def object_name(self) -> str:
        return self.value.partition("/")[2]


@dataclass(frozen=True, slots=True)
class Found:
    """An object that exists."""

    labels: Mapping[str, str]
    data: Mapping[str, str]
    """The text of each file it holds, decoded."""


def foreign(found: Mapping[Held, Found]) -> list[Held]:
    """The objects that this Job did not make."""
    return [held for held, there in found.items() if there.labels.get(OWNER_LABEL) != OWNER]


def refusal(namespace: str, objects: Collection[Held]) -> str:
    """What a person reads when the Job refuses *objects*."""
    names = " ".join(objects)
    return (
        f"nixkube-init-keys: not made by nixkube, or by a version from before the label: {names}\n"
        "Nothing was changed. If these are the keys of this cluster, label them and deploy again:\n"
        f"  kubectl --namespace {namespace} label {names} {OWNER_LABEL}={OWNER}\n"
        "If you do not know them, delete them and deploy again, and nixkube makes new keys:\n"
        f"  kubectl --namespace {namespace} delete {names}"
    )


def ssh_key_pair() -> dict[str, str]:
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
    return {
        "id_ed25519": key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode(),
        "id_ed25519.pub": f"{public}\n",
    }


def ssh_public(public: str) -> dict[str, str]:
    """What sshd and ssh read to know the holder of the key: any host that shows it is one of ours."""
    line = public.strip()
    return {"authorized_keys": f"{line}\n", "ssh_known_hosts": f"* {line}\n"}


def nix_key_pair() -> dict[str, str]:
    """A signing key in the format of ``nix key generate-secret``: libsodium's secret key is the seed, then the
    public key."""
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes_raw()
    secret = key.private_bytes_raw() + public
    return {
        "nix_ed25519": f"{SIGNING_KEY_NAME}:{base64.b64encode(secret).decode()}",
        "nix_ed25519.pub": f"{SIGNING_KEY_NAME}:{base64.b64encode(public).decode()}",
    }


def missing(found: Mapping[Held, Found]) -> dict[Held, dict[str, str]]:
    """The content of each object to make. A key that exists stays, and its public half is written again when it is
    gone."""
    made: dict[Held, dict[str, str]] = {}
    if Held.SSH_KEY not in found:
        made[Held.SSH_KEY] = ssh_key_pair()
        made[Held.SSH_PUBLIC] = ssh_public(made[Held.SSH_KEY]["id_ed25519.pub"])
    elif Held.SSH_PUBLIC not in found:
        made[Held.SSH_PUBLIC] = ssh_public(found[Held.SSH_KEY].data["id_ed25519.pub"])
    if Held.NIX_KEY not in found:
        made[Held.NIX_KEY] = nix_key_pair()
    return made


async def _find(api: Api, namespace: str, held: Held) -> tuple[Found, Secret | ConfigMap] | None:
    kind = ConfigMap if held is Held.SSH_PUBLIC else Secret
    field = {"metadata.name": held.object_name}
    # Read to the end: a `return` from the loop leaves kr8s' generators open, and the event loop then logs
    # "generator didn't stop after athrow()" for each as it closes.
    items = [item async for item in kind.list(namespace=namespace, api=api, field_selector=field)]
    for item in items:
        if not isinstance(item, (Secret, ConfigMap)):  # `list` gives a dict only with `raw`
            continue
        raw: dict[str, Any] = item.raw  # any Kubernetes object
        data = dict(raw.get("data") or {})
        if kind is Secret:
            data = {name: base64.b64decode(value).decode() for name, value in data.items()}
        return Found(labels=dict(raw["metadata"].get("labels") or {}), data=data), item
    return None


async def _write(api: Api, namespace: str, held: Held, data: dict[str, str]) -> None:
    metadata = {"name": held.object_name, "namespace": namespace, "labels": {OWNER_LABEL: OWNER}}
    if held is Held.SSH_PUBLIC:
        await ConfigMap({"metadata": metadata, "data": data}, api=api).create()
    else:
        await Secret({"metadata": metadata, "stringData": data}, api=api).create()


async def run(namespace: str) -> int:
    api = await kr8s.asyncio.api()
    there = {held: seen for held in Held if (seen := await _find(api, namespace, held)) is not None}
    found = {held: seen for held, (seen, _) in there.items()}
    if refused := foreign(found):
        print(refusal(namespace, refused), file=sys.stderr, flush=True)
        return REFUSED
    for held, data in missing(found).items():
        if held in there:
            await there[held][1].patch({"data": data})
        else:
            # A second writer makes this fail, and the retry then reads what that one wrote.
            await _write(api, namespace, held, data)
        print(f"nixkube-init-keys: wrote {held}", flush=True)
    return 0


def main() -> int:
    namespace = os.environ.get("KUBE_NAMESPACE")
    if not namespace:
        print("nixkube-init-keys: KUBE_NAMESPACE is unset", file=sys.stderr)
        return 2
    return anyio.run(run, namespace)


if __name__ == "__main__":
    sys.exit(main())
