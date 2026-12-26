# SPDX-License-Identifier: Apache-2.0

"""What the init Job makes, and what it refuses (nixidae/security#35). ``nix/uml/ci.py`` runs the Job itself."""

import base64
from collections.abc import AsyncIterator
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_ssh_private_key, load_ssh_public_key
from kr8s.asyncio.objects import Secret

from src.init_keys import (
    OWNER,
    OWNER_LABEL,
    Found,
    Held,
    _find,
    foreign,
    missing,
    nix_key_pair,
    refusal,
    ssh_key_pair,
    ssh_public,
)

OURS = {OWNER_LABEL: OWNER}


def _made() -> dict[Held, Found]:
    return {held: Found(labels=OURS, data=data) for held, data in missing({}).items()}


def test_an_empty_namespace_gets_every_object() -> None:
    assert set(missing({})) == set(Held)


def test_the_objects_it_made_stay() -> None:
    made = _made()
    assert foreign(made) == []
    assert missing(made) == {}


@pytest.mark.parametrize("labels", [{}, {"app.kubernetes.io/name": "nixkube"}, {OWNER_LABEL: "someone"}])
@pytest.mark.parametrize("held", list(Held))
def test_an_object_without_our_label_is_foreign(held: Held, labels: dict[str, str]) -> None:
    found = {**_made(), held: Found(labels=labels, data={})}
    assert foreign(found) == [held]


def test_a_lost_public_half_comes_from_the_key_that_stays() -> None:
    made = _made()
    lost = made.pop(Held.SSH_PUBLIC)
    assert missing(made) == {Held.SSH_PUBLIC: lost.data}


def test_a_new_key_replaces_the_old_public_half() -> None:
    made = _made()
    old = made[Held.SSH_PUBLIC].data
    del made[Held.SSH_KEY]
    again = missing(made)
    assert set(again) == {Held.SSH_KEY, Held.SSH_PUBLIC}
    assert again[Held.SSH_PUBLIC] != old
    assert again[Held.SSH_PUBLIC] == ssh_public(again[Held.SSH_KEY]["id_ed25519.pub"])


def test_the_ssh_key_is_one_pair() -> None:
    pair = ssh_key_pair()
    private = load_ssh_private_key(pair["id_ed25519"].encode(), password=None)
    assert private.public_key() == load_ssh_public_key(pair["id_ed25519.pub"].encode())


def test_the_signing_key_is_what_nix_reads() -> None:
    pair = nix_key_pair()
    name, _, secret = pair["nix_ed25519"].partition(":")
    raw = base64.b64decode(secret)
    assert len(raw) == 64
    public = Ed25519PrivateKey.from_private_bytes(raw[:32]).public_key().public_bytes_raw()
    assert raw[32:] == public
    assert pair["nix_ed25519.pub"] == f"{name}:{base64.b64encode(public).decode()}"


def test_the_refusal_names_the_command_that_adopts_the_objects() -> None:
    text = refusal("nixkube", [Held.SSH_KEY, Held.NIX_KEY])
    assert f"kubectl --namespace nixkube label secret/ssh-key secret/nix-key {OWNER_LABEL}={OWNER}" in text


@pytest.mark.anyio
async def test_the_list_is_read_to_its_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A generator of kr8s that stays open ends in a traceback once the event loop closes it."""
    api: Any = object()
    ended = False

    async def listed(**_: object) -> AsyncIterator[Secret]:
        nonlocal ended
        yield Secret({"metadata": {"name": "ssh-key", "namespace": "nixkube", "labels": OURS}}, api=api)
        ended = True

    monkeypatch.setattr(Secret, "list", listed)
    found = await _find(api, "nixkube", Held.SSH_KEY)
    assert found is not None
    assert found[0].labels == OURS
    assert ended
