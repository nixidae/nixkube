# SPDX-License-Identifier: Apache-2.0

"""The loopback registry (`src/nri/registry.py`), nixidae/nixidae#1878."""

from __future__ import annotations

import datetime
import http.client
import json
import socket
import ssl
from pathlib import Path

import anyio
import anyio.to_thread
import pytest
from cryptography import x509

from src import readiness
from src.nri.registry import (
    INDEX_TYPE,
    MANIFEST_TYPE,
    Content,
    RegistryError,
    answer,
    bind_loopbacks,
    digest_of,
    install_ca,
    load_content,
    make_tls,
    run_registry,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


LAYER = b"layer"
CONFIG = b'{"architecture":"amd64"}'
MANIFEST = json.dumps({"config": digest_of(CONFIG), "layers": [digest_of(LAYER)]}).encode()
INDEX = json.dumps({"manifests": [{"digest": digest_of(MANIFEST), "mediaType": MANIFEST_TYPE}]}).encode()


@pytest.fixture
def layout(tmp_path: Path) -> Path:
    blobs = tmp_path / "layout" / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    for blob in (LAYER, CONFIG, MANIFEST):
        (blobs / digest_of(blob).removeprefix("sha256:")).write_bytes(blob)
    (tmp_path / "layout" / "index.json").write_bytes(INDEX)
    return tmp_path / "layout"


@pytest.fixture
def content(layout: Path) -> Content:
    return load_content(layout)


async def there(namespace: str, name: str) -> bool:
    return (namespace, name) == ("apps", "hello-abc")


async def broken(namespace: str, name: str) -> bool:
    raise ConnectionError("the API server is away")


def test_the_layout_is_read_whole(content: Content) -> None:
    assert content.index == INDEX
    assert content.index_digest == digest_of(INDEX)
    assert content.manifests == {digest_of(MANIFEST)}
    assert set(content.blobs) == {digest_of(b) for b in (LAYER, CONFIG, MANIFEST)}


def test_a_layout_without_its_manifest_is_refused(layout: Path) -> None:
    (layout / "blobs" / "sha256" / digest_of(MANIFEST).removeprefix("sha256:")).unlink()
    with pytest.raises(RegistryError, match="no blob for the manifests"):
        load_content(layout)


async def test_the_api_root_answers(content: Content) -> None:
    assert (await answer("GET", "/v2/", content, there)).status == 200


async def test_a_tag_of_a_resource_that_is_there_is_the_index(content: Content) -> None:
    reply = await answer("GET", "/v2/nkb/apps/hello-abc/manifests/latest", content, there)

    assert (reply.status, reply.body, reply.media_type, reply.digest) == (200, INDEX, INDEX_TYPE, digest_of(INDEX))


async def test_the_name_before_the_rename_still_answers(content: Content) -> None:
    reply = await answer("GET", "/v2/storepaths/apps/hello-abc/manifests/latest", content, there)

    assert (reply.status, reply.body) == (200, INDEX)


async def test_a_tag_of_a_resource_that_is_not_there_is_404(content: Content) -> None:
    reply = await answer("HEAD", "/v2/nkb/apps/gone-abc/manifests/latest", content, there)

    assert reply.status == 404
    assert json.loads(reply.body)["errors"][0]["code"] == "MANIFEST_UNKNOWN"


async def test_an_api_server_that_does_not_answer_is_503(content: Content) -> None:
    assert (await answer("GET", "/v2/nkb/apps/hello-abc/manifests/v1", content, broken)).status == 503


async def test_manifests_and_blobs_are_served_by_digest_without_a_lookup(content: Content) -> None:
    by_digest = {
        f"/v2/nkb/apps/any/manifests/{digest_of(INDEX)}": (INDEX, INDEX_TYPE),
        f"/v2/nkb/apps/any/manifests/{digest_of(MANIFEST)}": (MANIFEST, MANIFEST_TYPE),
        f"/v2/nkb/apps/any/blobs/{digest_of(LAYER)}": (LAYER, "application/octet-stream"),
    }
    for target, (body, media_type) in by_digest.items():
        reply = await answer("GET", target, content, broken)
        assert (reply.status, reply.body, reply.media_type) == (200, body, media_type), target


@pytest.mark.parametrize(
    "target",
    [
        "/v2/images/apps/hello-abc/manifests/latest",
        "/v2/nkb/hello-abc/manifests/latest",
        f"/v2/nkb/apps/hello-abc/blobs/{digest_of(b'nothing')}",
        f"/v2/nkb/apps/hello-abc/manifests/{digest_of(b'nothing')}",
        "/v1/_ping",
    ],
)
async def test_anything_else_is_404(content: Content, target: str) -> None:
    assert (await answer("GET", target, content, there)).status == 404


async def test_the_registry_is_read_only(content: Content) -> None:
    assert (await answer("PUT", "/v2/nkb/apps/hello-abc/manifests/v1", content, there)).status == 405


def test_the_ca_goes_where_the_host_has_etc_containers(tmp_path: Path) -> None:
    assert install_ca(tmp_path, 13337, b"ca") is None

    (tmp_path / "etc" / "containers").mkdir(parents=True)
    written = install_ca(tmp_path, 13337, b"ca")

    certs_d = tmp_path / "etc" / "containers" / "certs.d"
    assert written == certs_d / "localhost:13337" / "ca.crt"
    assert written.read_bytes() == b"ca"
    assert [p.name for p in certs_d.iterdir()] == ["localhost:13337"]
    assert [p.name for p in written.parent.iterdir()] == ["ca.crt"]


def test_the_server_certificate_names_localhost() -> None:
    tls = make_tls(datetime.datetime.now(datetime.UTC))
    cert = x509.load_pem_x509_certificate(tls.cert_pem)
    names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value

    assert names.get_values_for_type(x509.DNSName) == ["localhost"]
    assert names.get_values_for_type(x509.IPAddress) == []
    assert cert.issuer == x509.load_pem_x509_certificate(tls.ca_pem).subject


def test_a_loopback_whose_port_is_taken_is_reported() -> None:
    taken = socket.create_server(("127.0.0.1", 0))
    port = taken.getsockname()[1]
    try:
        bound = bind_loopbacks(None, port)
    finally:
        taken.close()
    for sock in bound.sockets:
        sock.close()

    assert "127.0.0.1" in bound.failures


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return int(probe.getsockname()[1])


def _get(port: int, ca: bytes, host: str, target: str) -> tuple[int, dict[str, str], bytes]:
    context = ssl.create_default_context(cadata=ca.decode())
    connection = http.client.HTTPSConnection(host, port, context=context, timeout=10)
    try:
        results = []
        # Two requests on one connection: the server keeps it open between them.
        for path in ("/v2/", target):
            connection.request("GET", path)
            response = connection.getresponse()
            results.append((response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()))
        return results[1]
    finally:
        connection.close()


async def test_the_registry_serves_https_with_the_ca_it_installs(layout: Path, tmp_path: Path) -> None:
    host_root = tmp_path / "host"
    (host_root / "etc" / "containers").mkdir(parents=True)
    port = _free_port()

    async with anyio.create_task_group() as tasks:
        await tasks.start(
            lambda task_status: run_registry(
                port=port,
                netns=None,
                host_root=host_root,
                content_root=layout,
                exists=there,
                task_status=task_status,
            )
        )
        ca = (host_root / "etc" / "containers" / "certs.d" / f"localhost:{port}" / "ca.crt").read_bytes()
        status, headers, body = await anyio.to_thread.run_sync(
            _get, port, ca, "localhost", "/v2/nkb/apps/hello-abc/manifests/latest"
        )
        missing, _, _ = await anyio.to_thread.run_sync(
            _get, port, ca, "localhost", "/v2/nkb/apps/gone-abc/manifests/latest"
        )
        tasks.cancel_scope.cancel()

    assert (status, body) == (200, INDEX)
    assert headers["docker-content-digest"] == digest_of(INDEX)
    assert headers["content-type"] == INDEX_TYPE
    assert missing == 404


async def test_readyz_asks_the_registry_and_names_one_that_does_not_answer(layout: Path, tmp_path: Path) -> None:
    """`/readyz` asks `GET /v2/` of the registry, so a node whose registry is down stops a rolling update."""
    host_root = tmp_path / "host"
    (host_root / "etc" / "containers").mkdir(parents=True)
    port = _free_port()

    assert (await readiness.probe_registry(port)) is not None, "nothing listens yet"
    async with anyio.create_task_group() as tasks:
        await tasks.start(
            lambda task_status: run_registry(
                port=port,
                netns=None,
                host_root=host_root,
                content_root=layout,
                exists=there,
                task_status=task_status,
            )
        )
        up = await readiness.probe_registry(port)
        tasks.cancel_scope.cancel()

    assert up is None
    result = readiness.answer(readiness.NodeEnv(None, None), None, None, "ConnectionRefusedError: refused")
    assert (result.status, result.body) == (503, "registry: ConnectionRefusedError: refused\n")
