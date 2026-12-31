"""The portal prints its own INFO messages with a time, level and logger name (#1703)."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from portal.config import Settings
from portal.log_setup import configure_logging

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def configure(monkeypatch):
    """Call configure_logging on a root logger with no handlers; levels are put back afterwards.

    pytest adds its own capture handlers to the root logger when a test starts, so the handlers
    are cleared right before the call, not in the fixture setup.
    """
    root = logging.getLogger()
    loggers = [root, *(logging.getLogger(name) for name in ("portal", "httpx", "httpcore"))]
    levels = [logger.level for logger in loggers]
    # An earlier test may have imported the app, which already gave these two a level.
    for logger in loggers[2:]:
        logger.setLevel(logging.NOTSET)

    def run(level, *, existing=None):
        monkeypatch.setattr(root, "handlers", list(existing or []))
        configure_logging(level)
        return root

    yield run
    # setLevel, not a plain attribute restore, so the loggers' cached levels are cleared too.
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


def test_portal_messages_show_at_info_and_libraries_stay_quiet(configure, capsys):
    configure("INFO")
    logging.getLogger("portal.meeting_source").info("meeting_agent action=connect room_id=%s", 1)
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/v1/listen?keyterm=x")
    logging.getLogger("faster_whisper").info("Processing audio with duration 00:03.000")

    err = capsys.readouterr().err
    line = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ INFO portal\.meeting_source: meeting_agent action=connect room_id=1$"
    assert re.search(line, err, re.M)
    assert "HTTP Request" not in err
    assert "Processing audio" not in err


def test_warnings_from_libraries_still_show_with_a_level(configure, capsys):
    configure("INFO")
    logging.getLogger("httpx").warning("connection reset")
    assert " WARNING httpx: connection reset" in capsys.readouterr().err


def test_the_level_can_be_raised(configure, capsys):
    configure("WARNING")
    logging.getLogger("portal.tts.worker").info("hidden")
    logging.getLogger("portal.tts.worker").warning("shown")
    err = capsys.readouterr().err
    assert "hidden" not in err
    assert "WARNING portal.tts.worker: shown" in err


def test_configuring_twice_prints_each_message_once(configure, capsys):
    root = configure("INFO")
    configure_logging("DEBUG")
    logging.getLogger("portal.api").debug("once only")
    assert capsys.readouterr().err.count("once only") == 1
    assert len(root.handlers) == 1


def test_a_root_level_set_to_info_before_startup_is_put_back_to_warning(configure, capsys):
    logging.getLogger().setLevel(logging.INFO)
    configure("INFO")
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/v1/listen?keyterm=x")
    assert "HTTP Request" not in capsys.readouterr().err


def test_logging_the_host_already_set_up_is_kept(configure):
    host = logging.NullHandler()
    logging.getLogger().setLevel(logging.ERROR)
    root = configure("DEBUG", existing=[host])
    assert root.handlers == [host]
    assert root.level == logging.ERROR
    assert logging.getLogger("portal").level == logging.DEBUG


def test_httpx_stays_quiet_when_the_host_logs_at_info(configure, capsys):
    logging.getLogger().setLevel(logging.INFO)
    configure("INFO", existing=[logging.StreamHandler()])
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/v1/listen?keyterm=x")
    logging.getLogger("httpcore.connection").info("connect_tcp.started host='api.example.com'")
    logging.getLogger("portal.meeting_source").info("meeting_agent action=connect")
    err = capsys.readouterr().err
    assert "HTTP Request" not in err
    assert "connect_tcp" not in err
    assert "meeting_agent action=connect" in err


def test_a_level_the_host_gave_httpx_is_kept(configure):
    logging.getLogger("httpx").setLevel(logging.DEBUG)
    configure("INFO", existing=[logging.NullHandler()])
    assert logging.getLogger("httpx").level == logging.DEBUG
    assert logging.getLogger("httpcore").level == logging.WARNING


@pytest.mark.parametrize(("given", "expected"), [("info", "INFO"), (" debug ", "DEBUG"), ("WARNING", "WARNING")])
def test_log_level_setting_accepts_any_case(given, expected):
    assert Settings(log_level=given).log_level == expected


def test_a_misspelt_log_level_is_refused():
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        Settings(log_level="verbose")


def test_the_app_prints_portal_info_and_keeps_httpx_quiet_by_default(tmp_path):
    """Import the app in a fresh process, away from any local .env or LOG_LEVEL."""
    env = {k: v for k, v in os.environ.items() if k != "LOG_LEVEL"}
    env["PYTHONPATH"] = str(ROOT)
    code = (
        "import logging, fastapi_app\n"
        "logging.getLogger('portal.meeting_source').info('hello 1703')\n"
        "logging.getLogger('httpx').info('HTTP Request: GET https://api.example.com/v1/listen?keyterm=x')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert re.search(r"^\S+ \S+ INFO portal\.meeting_source: hello 1703$", result.stderr, re.M)
    assert "HTTP Request" not in result.stderr
