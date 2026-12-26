"""The portal prints its own INFO messages with a time, level and logger name (#1703)."""

from __future__ import annotations

import logging
import re

import pytest
from pydantic import ValidationError

from portal.config import Settings
from portal.log_setup import configure_logging


@pytest.fixture
def fresh_logging(monkeypatch):
    """No handlers on the root logger, and the portal logger's level put back after the test."""
    root = logging.getLogger()
    portal = logging.getLogger("portal")
    level = portal.level
    monkeypatch.setattr(root, "handlers", [])
    yield root
    # setLevel, not a plain attribute restore, so the loggers' cached levels are cleared too.
    portal.setLevel(level)


def test_portal_messages_show_at_info_and_libraries_stay_quiet(fresh_logging, capsys):
    configure_logging("INFO")
    logging.getLogger("portal.meeting_source").info("meeting_agent action=connect room_id=%s", 1)
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com/v1/listen?keyterm=x")
    logging.getLogger("faster_whisper").info("Processing audio with duration 00:03.000")

    err = capsys.readouterr().err
    line = r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+ INFO portal\.meeting_source: meeting_agent action=connect room_id=1$"
    assert re.search(line, err, re.M)
    assert "HTTP Request" not in err
    assert "Processing audio" not in err


def test_warnings_from_libraries_still_show_with_a_level(fresh_logging, capsys):
    configure_logging("INFO")
    logging.getLogger("httpx").warning("connection reset")
    assert " WARNING httpx: connection reset" in capsys.readouterr().err


def test_the_level_can_be_raised(fresh_logging, capsys):
    configure_logging("WARNING")
    logging.getLogger("portal.tts.worker").info("hidden")
    logging.getLogger("portal.tts.worker").warning("shown")
    err = capsys.readouterr().err
    assert "hidden" not in err
    assert "WARNING portal.tts.worker: shown" in err


def test_configuring_twice_adds_one_handler(fresh_logging):
    configure_logging("INFO")
    configure_logging("DEBUG")
    # pytest adds its own capture handlers during a test, so count only ours.
    assert sum(getattr(h, "_voxbento", False) for h in fresh_logging.handlers) == 1
    assert logging.getLogger("portal").level == logging.DEBUG


def test_the_root_level_is_left_alone(fresh_logging):
    """Libraries keep logging exactly as before: their INFO records are not even created."""
    before = fresh_logging.level
    configure_logging("DEBUG")
    assert fresh_logging.level == before
    assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)


@pytest.mark.parametrize(("given", "expected"), [("info", "INFO"), (" debug ", "DEBUG"), ("WARNING", "WARNING")])
def test_log_level_setting_accepts_any_case(given, expected):
    assert Settings(log_level=given).log_level == expected


def test_a_misspelt_log_level_is_refused():
    with pytest.raises(ValidationError, match="LOG_LEVEL"):
        Settings(log_level="verbose")


def test_the_app_configures_logging_when_imported():
    import fastapi_app  # noqa: F401

    assert logging.getLogger("portal.meeting_source").isEnabledFor(logging.INFO)
    assert any(getattr(h, "_voxbento", False) for h in logging.getLogger().handlers)
