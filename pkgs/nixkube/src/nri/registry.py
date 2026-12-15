# SPDX-License-Identifier: Apache-2.0
"""A loopback OCI registry on each node, so a pod names its NixKubeBundle through `image`.

`localhost:<port>/nkb/<namespace>/<name>[:tag]` is one image under every name: scratch's layer of empty mount
points, with a config of its own (`scratchimage.nix` `registryLayout`). The runtime pulls it like any image, and NRI reads the name from the container (`bundle.image_resource`). A name whose resource is not there
answers 404, so the kubelet reports `ErrImagePull` and tries again. nixidae/nixidae#1878.

Measured on containerd 2.4.1 and CRI-O 1.37.2:
- containerd tries HTTPS to a loopback registry and does not verify it. It needs no configuration.
- CRI-O refuses plain HTTP and an unknown CA. It reads `/etc/containers/certs.d/<host:port>/ca.crt` on each pull,
  so the daemon writes its CA there at start. A `registries.conf.d` drop-in would need a SIGHUP to crio.

The daemon's pod has a network namespace of its own. A socket stays in the namespace it was made in, so a thread
enters the host's, binds both loopbacks, and ends; the daemon serves the sockets from its own namespace.
"""

from __future__ import annotations

import dataclasses
import datetime
import hashlib
import json
import os
import socket
import ssl
import threading
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import anyio.abc
import anyio.to_thread
import h11
import structlog
from anyio.streams.stapled import MultiListener
from anyio.streams.tls import TLSListener
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .bundle import KIND, NAME_RE, REGISTRY_HOST, REGISTRY_REPOSITORIES, REGISTRY_REPOSITORY

if TYPE_CHECKING:
    from anyio.abc import AnyByteStream, ByteStream

logger = structlog.get_logger("nixkube.nri.registry")

INDEX_TYPE: Final = "application/vnd.oci.image.index.v1+json"
MANIFEST_TYPE: Final = "application/vnd.oci.image.manifest.v1+json"
BLOB_TYPE: Final = "application/octet-stream"
JSON_TYPE: Final = "application/json"
# A pull is a handful of small requests; a connection idle this long is closed.
IDLE_TIMEOUT: Final = 60.0
CERTS_D: Final = Path("etc/containers/certs.d")
NAME_OPTION: Final = "NIXKUBE_REGISTRY_PORT"

Exists = Callable[[str, str], Awaitable[bool]]
"""Whether the NixKubeBundle *namespace*/*name* is there. Raises when it cannot tell."""


class RegistryError(RuntimeError):
    """The registry cannot serve: no loopback took its port, or the content is not an OCI layout."""


@dataclasses.dataclass(frozen=True, slots=True)
class Content:
    """The served image: its index, and every manifest, config and layer by digest."""

    index: bytes
    index_digest: str
    manifests: frozenset[str]
    blobs: Mapping[str, bytes]


def digest_of(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def load_content(root: Path) -> Content:
    """The OCI layout at *root*: `index.json` and `blobs/sha256/*`. Every blob is read now; the scratch image is a
    few kilobytes."""
    try:
        index = (root / "index.json").read_bytes()
        manifests = frozenset(entry["digest"] for entry in json.loads(index)["manifests"])
        blobs = {f"sha256:{path.name}": path.read_bytes() for path in (root / "blobs" / "sha256").iterdir()}
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RegistryError(f"{root} is not the OCI layout of the scratch image: {error}") from error
    if missing := manifests - blobs.keys():
        raise RegistryError(f"{root} has no blob for the manifests {sorted(missing)}")
    return Content(index=index, index_digest=digest_of(index), manifests=manifests, blobs=blobs)


@dataclasses.dataclass(frozen=True, slots=True)
class Answer:
    status: int
    body: bytes
    media_type: str = JSON_TYPE
    digest: str | None = None


def _error(status: int, code: str, message: str) -> Answer:
    return Answer(status, json.dumps({"errors": [{"code": code, "message": message}]}).encode())


async def answer(method: str, target: str, content: Content, exists: Exists) -> Answer:
    """The registry's answer to *method* on *target* (the distribution API, read-only). A manifest by tag asks
    *exists*; by digest it does not: the runtime asks by digest only after the tag."""
    if method not in ("GET", "HEAD"):
        return _error(405, "UNSUPPORTED", f"{method} is not supported: this registry is read-only")
    parts = target.partition("?")[0].strip("/").split("/")
    if parts == ["v2"]:
        return Answer(200, b"{}")
    if len(parts) < 4 or parts[0] != "v2" or parts[-2] not in ("manifests", "blobs"):
        return _error(404, "NOT_FOUND", f"{target} is not in the distribution API")
    repository, kind, reference = parts[1:-2], parts[-2], parts[-1]
    match repository:
        case [first, namespace, name] if (
            first in REGISTRY_REPOSITORIES and NAME_RE.fullmatch(namespace) and NAME_RE.fullmatch(name)
        ):
            pass
        case _:
            return _error(
                404, "NAME_UNKNOWN", f"use {REGISTRY_REPOSITORY}/<namespace>/<name>, not {'/'.join(repository)}"
            )
    if kind == "blobs":
        blob = content.blobs.get(reference)
        if blob is None:
            return _error(404, "BLOB_UNKNOWN", f"no blob {reference}")
        return Answer(200, blob, BLOB_TYPE, reference)
    if reference == content.index_digest:
        return Answer(200, content.index, INDEX_TYPE, reference)
    if reference in content.manifests:
        return Answer(200, content.blobs[reference], MANIFEST_TYPE, reference)
    if reference.startswith("sha256:"):
        return _error(404, "MANIFEST_UNKNOWN", f"no manifest {reference}")
    try:
        found = await exists(namespace, name)
    except Exception as error:  # any failure to ask the API server: the pull is tried again
        logger.warning("registry_lookup_failed", namespace=namespace, name=name, exc_info=True)
        return _error(503, "UNAVAILABLE", f"cannot read {KIND} {namespace}/{name}: {error}")
    if not found:
        return _error(404, "MANIFEST_UNKNOWN", f"{KIND} {namespace}/{name} is not there")
    return Answer(200, content.index, INDEX_TYPE, content.index_digest)


async def _next_event(conn: h11.Connection, stream: ByteStream) -> object:  # object: any h11 event
    while (event := conn.next_event()) is h11.NEED_DATA:
        try:
            data = await stream.receive()
        except (anyio.EndOfStream, anyio.BrokenResourceError):
            data = b""
        conn.receive_data(data)
    return event


async def _respond(conn: h11.Connection, stream: ByteStream, method: str, reply: Answer) -> None:
    headers = [
        ("content-type", reply.media_type),
        ("content-length", str(len(reply.body))),
        ("docker-distribution-api-version", "registry/2.0"),
    ]
    if reply.digest is not None:
        headers.append(("docker-content-digest", reply.digest))
    await stream.send(conn.send(h11.Response(status_code=reply.status, headers=headers)) or b"")
    if method != "HEAD" and reply.body:
        await stream.send(conn.send(h11.Data(data=reply.body)) or b"")
    await stream.send(conn.send(h11.EndOfMessage()) or b"")


async def serve_connection(stream: ByteStream, content: Content, exists: Exists) -> None:
    """HTTP/1.1 on one connection, request after request, until the client closes it or idles."""
    conn = h11.Connection(h11.SERVER)
    async with stream:
        try:
            while True:
                with anyio.move_on_after(IDLE_TIMEOUT):
                    event = await _next_event(conn, stream)
                    if not isinstance(event, h11.Request):
                        return
                    while not isinstance(await _next_event(conn, stream), h11.EndOfMessage):
                        pass
                    method, target = event.method.decode(), event.target.decode()
                    reply = await answer(method, target, content, exists)
                    logger.debug("registry_request", method=method, target=target, status=reply.status)
                    await _respond(conn, stream, method, reply)
                    if conn.our_state is h11.MUST_CLOSE or conn.their_state is h11.MUST_CLOSE:
                        return
                    conn.start_next_cycle()
                    continue
                return
        except h11.RemoteProtocolError as error:
            logger.debug("registry_bad_request", error=str(error))
        except (anyio.BrokenResourceError, anyio.ClosedResourceError, ssl.SSLError):
            pass  # the client went away mid-answer


class _TLSListener(TLSListener):
    @staticmethod
    async def handle_handshake_error(exc: BaseException, stream: AnyByteStream) -> None:
        await anyio.aclose_forcefully(stream)
        # CRI-O without the CA, or anything else on the port: the client's own error says more.
        logger.info("registry_handshake_failed", error=str(exc))
        if not isinstance(exc, Exception):
            raise exc


@dataclasses.dataclass(frozen=True, slots=True)
class Tls:
    ca_pem: bytes
    cert_pem: bytes
    context: ssl.SSLContext


def make_tls(now: datetime.datetime) -> Tls:
    """A CA and a server certificate for `localhost`, made in memory. The key never reaches a file: the
    context loads it through a memfd."""
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nixkube registry CA")])
    not_before, not_after = now - datetime.timedelta(hours=1), now + datetime.timedelta(days=3650)
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    names = [x509.DNSName(REGISTRY_HOST)]
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, REGISTRY_HOST)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    ca_pem = ca.public_bytes(serialization.Encoding.PEM)
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    chain = cert_pem + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    with open(os.memfd_create("nixkube-registry-tls"), "wb") as memfd:
        memfd.write(chain)
        memfd.flush()
        context.load_cert_chain(f"/proc/self/fd/{memfd.fileno()}")
    return Tls(ca_pem=ca_pem, cert_pem=cert_pem, context=context)


def install_ca(host_root: Path, port: int, ca_pem: bytes) -> Path | None:
    """Write *ca_pem* as `certs.d/localhost:<port>/ca.crt`, where the host has `/etc/containers` (CRI-O's, and
    podman's). The file is replaced whole. The path written, or None on a host without the directory."""
    if not (host_root / "etc/containers").is_dir():
        return None
    directory = host_root / CERTS_D / f"{REGISTRY_HOST}:{port}"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "ca.crt"
    partial_file = directory / ".ca.crt.nixkube"
    partial_file.write_bytes(ca_pem)
    partial_file.replace(target)
    return target


@dataclasses.dataclass(frozen=True, slots=True)
class Bound:
    sockets: tuple[socket.socket, ...]
    failures: Mapping[str, str]


LOOPBACKS: Final = ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1"))


def bind_loopbacks(netns: Path | None, port: int) -> Bound:
    """Listening sockets on *port* of each loopback in the network namespace *netns* (None: this thread's), and why
    a loopback has none.

    A thread of its own enters the namespace and ends after the bind: `setns(CLONE_NEWNET)` moves only the calling
    thread, and a pooled thread would carry the host's namespace into later work."""
    sockets: list[socket.socket] = []
    failures: dict[str, str] = {}

    def bind() -> None:
        if netns is not None:
            try:
                with open(netns) as namespace:
                    os.setns(namespace.fileno(), os.CLONE_NEWNET)
            except OSError as error:
                failures["netns"] = f"cannot enter {netns}: {error}"
                return
        for family, address in LOOPBACKS:
            try:
                sockets.append(socket.create_server((address, port), family=family))
            except OSError as error:
                failures[address] = str(error)

    thread = threading.Thread(target=bind, name="registry-bind")
    thread.start()
    thread.join()
    return Bound(tuple(sockets), failures)


async def run_registry(
    *,
    port: int,
    netns: Path | None,
    host_root: Path,
    content_root: Path,
    exists: Exists,
    task_status: anyio.abc.TaskStatus[None] = anyio.TASK_STATUS_IGNORED,
) -> None:
    """Serve the registry on the host's loopbacks until cancelled. Raises when neither loopback takes *port*.

    It also listens on *port* of the pod's own loopbacks, where `/readyz` asks it (`readiness.probe_registry`).
    One `MultiListener` serves every socket, so an answer there is the same serving loop the runtime pulls from;
    the host's bind is checked here, at start. nixidae/nixidae#1798 follow-up: the node daemons roll with
    `RollingUpdate`, and a node whose registry does not answer stops the roll."""
    content = await anyio.to_thread.run_sync(load_content, content_root)
    bound = await anyio.to_thread.run_sync(bind_loopbacks, netns, port)
    for address, failure in bound.failures.items():
        logger.warning("registry_bind_failed", address=address, port=port, error=failure)
    if not bound.sockets:
        raise RegistryError(
            f"the registry took no loopback on port {port} ({'; '.join(f'{a}: {f}' for a, f in bound.failures.items())});"
            f" free the port or set {NAME_OPTION}"
        )
    # `None`: this process's own namespace, the pod's. A failure here leaves `/readyz` reporting the registry.
    # With no *netns* the host's loopbacks are this namespace's already, and serve `/readyz` as they are.
    own = await anyio.to_thread.run_sync(bind_loopbacks, None, port) if netns is not None else Bound((), {})
    for address, failure in own.failures.items():
        logger.warning("registry_bind_failed", address=address, port=port, error=failure, namespace="pod")
    tls = await anyio.to_thread.run_sync(make_tls, datetime.datetime.now(datetime.UTC))
    written = await anyio.to_thread.run_sync(install_ca, host_root, port, tls.ca_pem)
    listeners = [
        _TLSListener(await anyio.abc.SocketListener.from_socket(sock), tls.context, standard_compatible=False)
        for sock in (*bound.sockets, *own.sockets)
    ]
    logger.info(
        "registry_listening",
        port=port,
        addresses=[sock.getsockname()[0] for sock in bound.sockets],
        pod_addresses=[sock.getsockname()[0] for sock in own.sockets],
        index=content.index_digest,
        ca=str(written) if written else None,
    )
    task_status.started()
    await MultiListener(listeners).serve(partial(serve_connection, content=content, exists=exists))
