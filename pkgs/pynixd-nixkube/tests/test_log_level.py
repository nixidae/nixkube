# SPDX-License-Identifier: Apache-2.0

"""A pod logs at pynixd's `log_level` and above, and does not render the events below it.

structlog's default wrapper passed every level: sg1's central pod rendered each debug event, and formatting the
traceback of a `log.debug(..., exc_info=True)` read source files on the event loop (a 3 s stall under I/O load).
"""

from collections.abc import Iterator

import pytest
import structlog

from pynixd_nixkube.setup import configure_logging


class _Raises:
    def __repr__(self) -> str:
        raise AssertionError("rendered an event below the level")


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    yield
    structlog.reset_defaults()


@pytest.mark.parametrize("kubernetes", [False, True])
def test_events_below_the_level_are_not_rendered(
    kubernetes: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if kubernetes:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    else:
        monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    configure_logging("WARNING")
    log = structlog.get_logger("test")
    try:
        raise RuntimeError("a store did not answer")
    except RuntimeError:
        log.debug("below", value=_Raises(), exc_info=True)
        log.info("below", value=_Raises())
        log.warning("at_the_level")
    out = capsys.readouterr().out
    assert "below" not in out
    assert "at_the_level" in out


def test_the_level_name_is_case_blind(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("info")
    structlog.get_logger("test").info("shown")
    assert "shown" in capsys.readouterr().out
