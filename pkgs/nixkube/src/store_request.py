# SPDX-License-Identifier: Apache-2.0
"""Ask the node's nixkube for store paths (`nri/store_requests.py`). nixidae/nixidae#1970.

    nixkube-store-request [--socket PATH | --vsock PORT] [--load-db] STORE_PATH...

The answer goes to stdout as JSON. `--load-db` also loads its registration into this process's Nix database,
with `nix-store --load-db`. A libkrun guest reaches the socket over vsock: the launcher connects a guest port to it.

Standard library only: a guest runs this without the plugin's dependencies.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DEFAULT_SOCKET: Final = Path("/run/nixkube-store/sock")
HOST_CID: Final = 2
"""vsock's address of the host, which is where libkrun answers a guest."""
MAX_ANSWER: Final = 64 << 20


class RequestFailed(RuntimeError):
    """nixkube refused the request, or did not answer. The message is its reason."""


@dataclass(frozen=True, slots=True)
class Answer:
    paths: list[str]
    """The closure of what was asked."""
    added: list[str]
    """What nixkube bound for this request; the rest was there."""
    registration: str
    """`nix-store --dump-db` of the closure."""


def parse_answer(line: bytes) -> Answer:
    value = json.loads(line)
    if "error" in value:
        raise RequestFailed(str(value["error"]))
    return Answer(paths=list(value["paths"]), added=list(value["added"]), registration=str(value["registration"]))


def exchange(connection: socket.socket, paths: list[str]) -> Answer:
    """Send one request on *connection* and read its answer."""
    connection.sendall((json.dumps({"paths": paths}) + "\n").encode())
    received = bytearray()
    while not received.endswith(b"\n"):
        chunk = connection.recv(1 << 16)
        if not chunk:
            raise RequestFailed("nixkube closed the connection without an answer")
        received += chunk
        if len(received) > MAX_ANSWER:
            raise RequestFailed(f"the answer is longer than {MAX_ANSWER} bytes")
    return parse_answer(bytes(received))


def connect(socket_path: Path | None, vsock_port: int | None) -> socket.socket:
    if vsock_port is not None:
        connection = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        connection.connect((HOST_CID, vsock_port))
        return connection
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.connect(str(socket_path or DEFAULT_SOCKET))
    return connection


def request(paths: list[str], socket_path: Path | None = None, vsock_port: int | None = None) -> Answer:
    with connect(socket_path, vsock_port) as connection:
        return exchange(connection, paths)


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the node's nixkube for store paths.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--socket", type=Path, help=f"the Unix socket (default {DEFAULT_SOCKET})")
    where.add_argument("--vsock", type=int, metavar="PORT", help="a vsock port on the host")
    parser.add_argument("--load-db", action="store_true", help="load the registration with nix-store --load-db")
    parser.add_argument("paths", nargs="+", metavar="STORE_PATH")
    args = parser.parse_args()
    try:
        answer = request(args.paths, args.socket, args.vsock)
    except (OSError, RequestFailed) as error:
        print(f"nixkube-store-request: {error}", file=sys.stderr)
        raise SystemExit(1) from error
    if args.load_db:
        subprocess.run(["nix-store", "--load-db"], input=answer.registration.encode(), check=True)
    print(json.dumps({"paths": answer.paths, "added": answer.added}))


if __name__ == "__main__":
    main()
