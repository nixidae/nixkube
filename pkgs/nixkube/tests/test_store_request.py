# SPDX-License-Identifier: Apache-2.0

"""The requester's side of a store request (`src/store_request.py`). nixidae/nixidae#1970."""

import json
import socket

import pytest

from src.store_request import Answer, RequestFailed, exchange

HELLO = "/nix/store/" + "a" * 32 + "-hello-2.12"


def answered(reply: bytes) -> tuple[Answer | None, Exception | None, bytes]:
    """Run `exchange` against a peer that sends *reply*, in parts. Answers the result and what the peer read."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        for part in (reply[:5], reply[5:]):
            theirs.sendall(part)
        theirs.shutdown(socket.SHUT_WR)
        try:
            result: Answer | None = exchange(ours, [HELLO])
            error: Exception | None = None
        except RequestFailed as failure:
            result, error = None, failure
        return result, error, theirs.recv(1 << 16)


def test_the_request_is_one_json_line_and_the_answer_is_parsed() -> None:
    reply = json.dumps({"paths": [HELLO], "added": [HELLO], "registration": f"{HELLO}\n"}).encode() + b"\n"

    answer, error, sent = answered(reply)

    assert error is None
    assert sent == json.dumps({"paths": [HELLO]}).encode() + b"\n"
    assert answer == Answer(paths=[HELLO], added=[HELLO], registration=f"{HELLO}\n")


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (json.dumps({"error": "namespace refused"}).encode() + b"\n", "namespace refused"),
        (b'{"paths": [', "without an answer"),
    ],
)
def test_a_refusal_or_a_cut_answer_fails_with_its_reason(reply: bytes, reason: str) -> None:
    _, error, _ = answered(reply)

    assert isinstance(error, RequestFailed)
    assert reason in str(error)
