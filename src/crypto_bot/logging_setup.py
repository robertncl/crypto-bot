"""Centralized logging configuration."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

LOGGER_NAME = "crypto_bot"

# Query parameters that carry a credential or a request signature.
_SECRET_PARAM = re.compile(
    r"(?i)\b(access_?key(?:_?id)?|api_?key|key|secret|signature|sign|sig|passphrase|token)"
    r"=[^&\s\"']+"
)
_CREDENTIAL_VAR = re.compile(r"_API_(KEY|SECRET|PASSWORD)$")
_REDACTED = "[redacted]"


def redact(text: str) -> str:
    """``text`` without API credentials or request signatures.

    ccxt puts the whole request URL into network errors, and private endpoints carry a
    signature there (Binance) or even the API key itself (HTX). Those messages end up in
    log files and pasted bug reports.
    """
    for name, value in os.environ.items():
        value = value.strip()
        # Very short values are placeholders; replacing them would mangle ordinary text.
        if len(value) >= 6 and _CREDENTIAL_VAR.search(name):
            text = text.replace(value, _REDACTED)
    return _SECRET_PARAM.sub(rf"\1={_REDACTED}", text)


class RedactingFormatter(logging.Formatter):
    """Applies :func:`redact` to the finished record, traceback included."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(level: str = "INFO", file: str | None = None) -> logging.Logger:
    """Configure and return the bot's logger. Idempotent across calls."""
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level.upper())

    # Avoid stacking duplicate handlers if called more than once.
    if logger.handlers:
        return logger

    fmt = RedactingFormatter(
        "%(asctime)s %(levelname)-7s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    if file:
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Trading logs record balances, orders and raw exchange errors: create the file
        # readable by its owner only. (An existing file keeps the mode it already has.)
        path.touch(mode=0o600, exist_ok=True)
        file_handler = logging.FileHandler(path)
        file_handler.setFormatter(fmt)
        logger.addHandler(file_handler)

    logger.propagate = False
    return logger
