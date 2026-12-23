"""crypto_bot.logging_setup: console + optional file handler, idempotent setup."""

from __future__ import annotations

import logging

import pytest

from crypto_bot.logging_setup import LOGGER_NAME, redact, setup_logging


@pytest.fixture(autouse=True)
def _clean_logger():
    # setup_logging mutates the process-wide logger named LOGGER_NAME. pytest's own
    # log-capture handler attaches to it between this fixture's setup and the test
    # body running, so `logger.handlers` isn't reliably empty at that point — every
    # test below clears it again as its first statement, immediately before the call
    # under test. This fixture's job is just to leave the logger as it found it
    # (level/propagate included) once the test is done.
    logger = logging.getLogger(LOGGER_NAME)
    level = logger.level
    propagate = logger.propagate
    yield
    logger.handlers.clear()
    logger.setLevel(level)
    logger.propagate = propagate


def _clean():
    logger = logging.getLogger(LOGGER_NAME)
    logger.handlers.clear()
    return logger


def test_setup_logging_returns_the_named_logger():
    _clean()
    logger = setup_logging("INFO")
    assert logger.name == LOGGER_NAME
    assert logger.level == logging.INFO


def test_setup_logging_adds_a_console_handler_and_disables_propagation():
    _clean()
    logger = setup_logging("DEBUG")
    assert logger.propagate is False
    assert any(isinstance(h, logging.StreamHandler) for h in logger.handlers)


def test_setup_logging_level_is_case_insensitive():
    _clean()
    logger = setup_logging("warning")
    assert logger.level == logging.WARNING


def test_setup_logging_is_idempotent_and_does_not_stack_handlers():
    _clean()
    first = setup_logging("INFO")
    n_handlers = len(first.handlers)
    second = setup_logging("DEBUG")  # a second call, even with a different level
    assert second is first
    assert len(second.handlers) == n_handlers  # no duplicate handlers added


def test_setup_logging_adds_a_file_handler_when_given_a_path(tmp_path):
    _clean()
    log_file = tmp_path / "nested" / "bot.log"
    logger = setup_logging("INFO", str(log_file))
    assert any(isinstance(h, logging.FileHandler) for h in logger.handlers)
    assert log_file.parent.is_dir()  # parent directories created on demand

    logger.info("hello")
    for h in logger.handlers:
        h.flush()
    assert "hello" in log_file.read_text()


def test_a_new_log_file_is_readable_by_its_owner_only(tmp_path):
    import os
    import stat

    _clean()
    path = tmp_path / "logs" / "bot.log"
    setup_logging("INFO", str(path))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


# -- credentials never reach the log -------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    ("binance GET https://x/api/v3/account?timestamp=1&recvWindow=5000&signature=ab12",
     "binance GET https://x/api/v3/account?timestamp=1&recvWindow=5000&signature=[redacted]"),
    ("htx GET https://x/v1?AccessKeyId=abc&SignatureMethod=HmacSHA256&Signature=%2FE4%3D",
     "htx GET https://x/v1?AccessKeyId=[redacted]&SignatureMethod=HmacSHA256"
     "&Signature=[redacted]"),
    ("BUY BTC/USDT 0.5 @ 100 (fee 0.1)", "BUY BTC/USDT 0.5 @ 100 (fee 0.1)"),
])
def test_redact_strips_credentials_from_request_urls(text, expected):
    assert redact(text) == expected


def test_redact_removes_configured_credentials_wherever_they_appear(monkeypatch):
    monkeypatch.setenv("BINANCE_API_SECRET", " s3cr3t-value ")
    monkeypatch.setenv("BYBIT_API_KEY", "x")  # a placeholder must not mangle the text
    assert redact("next: s3cr3t-value") == "next: [redacted]"


def test_logged_tracebacks_are_redacted(tmp_path):
    _clean()
    path = tmp_path / "bot.log"
    logger = setup_logging("INFO", str(path))
    try:
        raise RuntimeError("GET https://x/account?signature=deadbeef")
    except RuntimeError:
        logger.exception("unexpected error")
    text = path.read_text()
    assert "RuntimeError" in text and "signature=[redacted]" in text
    assert "deadbeef" not in text
