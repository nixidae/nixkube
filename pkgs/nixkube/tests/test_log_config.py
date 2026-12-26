# SPDX-License-Identifier: Apache-2.0
"""The controllers log as the node pods do. A process each: structlog's configuration is the process's own."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Final

import pytest

if TYPE_CHECKING:
    from pathlib import Path

ROLLOUT_ENV: Final = {
    "NAMESPACE": "nixkube",
    "REVERT_DELAY": "1",
    "RESYNC_SECONDS": "1",
    "JOB_TTL_SECONDS": "1",
    "STORE_WAIT_SECONDS": "1",
    "NODE_DRAIN_SECONDS": "1",
}

PROGRAM: Final = """
import sys
from pathlib import Path

import anyio

from src import log_config, {module} as controller


def run(*args, **kwargs):
    controller.logger.debug("detail")
    controller.logger.info("started", path=Path("/x"))


log_config.LOGGING_CONFIG = Path(sys.argv[1])
anyio.run = run
controller.main()
"""


def _lines(module: str, config: dict[str, object], tmp_path: Path) -> list[str]:
    file = tmp_path / "logging.json"
    file.write_text(json.dumps(config))
    ran = subprocess.run(
        [sys.executable, "-c", PROGRAM.format(module=module), str(file)],
        env={**os.environ, **ROLLOUT_ENV},
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout.splitlines()


@pytest.mark.parametrize(
    ("module", "logger"),
    [("nixos_rollout", "nixkube.nixos_rollout"), ("bundle_controller", "nixkube.bundles")],
)
class TestAController:
    def test_writes_a_json_object_on_each_line(self, module: str, logger: str, tmp_path: Path) -> None:
        lines = _lines(module, {"loggers": {"nixkube": {"level": "INFO"}}}, tmp_path)
        assert [line[:1] for line in lines] == ["{"], lines
        assert json.loads(lines[0]) == {"event": "started", "level": "info", "logger": logger, "path": "/x"}

    def test_takes_its_own_level(self, module: str, logger: str, tmp_path: Path) -> None:
        config: dict[str, object] = {
            "renderer": "logfmt",
            "loggers": {"nixkube": {"level": "WARNING"}, logger: {"level": "DEBUG"}},
        }
        lines = _lines(module, config, tmp_path)
        assert [set(line.split()) for line in lines] == [
            {"event=detail", f"logger={logger}", "level=debug"},
            {"event=started", "path=/x", f"logger={logger}", "level=info"},
        ]
