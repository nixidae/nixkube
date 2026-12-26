# SPDX-License-Identifier: Apache-2.0

"""How the programs of nixkube log: one format and one set of levels, from ``nixkube.loggingConfig``.

It imports nothing of nixkube: the controllers run in pods far smaller than a node's.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import TypedDict

import structlog

LOGGING_CONFIG = Path("/etc/nix/logging.json")
"""``nixkube.loggingConfig`` as JSON, from the ConfigMap ``nix-node``."""


class LoggerLevel(TypedDict, total=False):
    level: str


class LoggingConfig(TypedDict, total=False):
    renderer: str
    loggers: dict[str, LoggerLevel]
    root: LoggerLevel


def read_logging_config() -> LoggingConfig | None:
    """The configuration of :data:`LOGGING_CONFIG`; ``None`` without the file."""
    try:
        config: LoggingConfig = json.loads(LOGGING_CONFIG.read_text())
    except FileNotFoundError:
        return None
    return config


def configure_logging(config: LoggingConfig) -> None:
    """Log in the format and at the levels of *config*."""
    configure_structlog(config.get("renderer", "json"))
    for name, settings in config.get("loggers", {}).items():
        if "level" in settings:
            logging.getLogger(name).setLevel(settings["level"])
    logging.getLogger().setLevel(config.get("root", {}).get("level", "WARNING"))


def configure_structlog(renderer: str = "json") -> None:
    """Configure structlog with stdlib integration and chosen renderer.

    Sets up a shared processor chain for both structlog and stdlib loggers
    (third-party libraries like kr8s, grpclib). The ProcessorFormatter routes
    all log records through structlog processors so output format is uniform
    regardless of source.

    Args:
        renderer: "json" (default, for production/Kubernetes) or "console" (for dev)
    """
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.StackInfoRenderer(),
    ]

    if renderer == "console":
        # Auto-detect colors: use ANSI only when stdout is a real terminal.
        # In a Kubernetes container stdout is a pipe (isatty=False), so colors are
        # disabled and the output stays plain text — safe for log aggregators and
        # copy-paste. Colors are enabled automatically when running in a local terminal.
        final_renderer: structlog.types.Processor = structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty())
    elif renderer == "logfmt":
        # Logfmt: key=value pairs on a single line, human-readable and machine-parseable.
        final_renderer = structlog.processors.LogfmtRenderer()
    else:
        # JSON (default). No asctime — Kubernetes captures stdout with its own timestamps.
        # default=str converts non-serializable types (e.g. Path values) to strings.
        final_renderer = structlog.processors.JSONRenderer(default=str)

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # ConsoleRenderer formats exceptions natively; ExceptionRenderer is only
    # needed for machine-readable formats (json/logfmt) to serialize exc_info.
    pre_render: list[structlog.types.Processor] = (
        [] if renderer == "console" else [structlog.processors.ExceptionRenderer()]
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            *pre_render,
            final_renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
