"""Minimal stderr diagnostics for the command-line interface."""

from __future__ import annotations

import sys

from loguru import logger


def configure_diagnostics(*, verbose: bool = False) -> None:
    """Configure Loguru without competing with structured stdout output."""

    logger.remove()
    logger.add(
        sys.stderr,
        level="DEBUG" if verbose else "WARNING",
        format="<level>{level}: {message}</level>",
        colorize=sys.stderr.isatty(),
        backtrace=False,
        diagnose=False,
    )
