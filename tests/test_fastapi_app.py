"""Integration tests for FastAPI app — Phase 1C WebSocket protocol and REST API."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import threading
from pathlib import Path
from unittest.mock import AsyncMock, patch

# Force auth off for all tests — setdefault would not override an already-set env var,
# so use an unconditional assignment to guarantee a deterministic baseline.
os.environ["BOOTH_ACCESS_TOKEN"] = ""

import anyio
import pytest
from fastapi.testclient import TestClient
from fastapi.websockets import WebSocketDisconnect

from fastapi_app import app
from portal.auth import create_participant_token, create_user_token
from portal.database import create_booth, create_event, create_room, get_session
from portal.models import Room, RoomTranslationLanguage
from portal.websockets.manager import listener_manager, tts_manager

client = TestClient(app)


def _expect_refusal(ws, timeout: float = 5.0) -> None:
    """Read a socket the server should refuse, raising its WebSocketDisconnect.

    The refusal comes after accept(), so it is the first frame. Fail instead of
    hanging if the server let the socket in.
    """
    outcome: list[BaseException] = []

    def read() -> None:
        try:
            ws.receive_bytes()
        except BaseException as exc:  # handed to the test thread below
            outcome.append(exc)
        else:
            outcome.append(AssertionError("the server sent data instead of refusing the socket"))

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    if not outcome:
        pytest.fail("the server kept the socket open instead of refusing it")
    raise outcome[0]


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    import anyio

    from portal.config import settings
    from portal.database import configure, dispose, init_db

    monkeypatch.setattr(settings, "debug", True)
    configure("sqlite+aiosqlite://")
    anyio.run(init_db)
    yield
    anyio.run(dispose)


def _interpreter_cookie(event_slug: str = "test-event", language_code: str = "en") -> dict:
    """Return a cookies dict with a valid interpreter session_token."""
    tok = create_participant_token(
        booth_id=1,
        role="interpreter",
        event_slug=event_slug,
        room_id=1,
        language_code=language_code,
    )
    return {"session_token": tok}


def _admin_user_cookie() -> dict:
    """Return a cookies dict with a valid is_admin user_token.

    Admin powers come from the live user record (#757), so the Admin is created
    in the test database first.
    """
    import anyio

    from portal.database import create_user, get_session, get_user_by_email

    async def admin_id() -> int:
        async with get_session() as session:
            user = await get_user_by_email(session, "admin@test.com")
            if user is None:
                user = await create_user(session, email="admin@test.com", display_name="Admin", is_admin=True)
            return user.id

    tok = create_user_token(user_id=anyio.run(admin_id), email="admin@test.com", is_admin=True)
    return {"user_token": tok}


# Convenience alias: admin user token has event_admin role and no scope restriction,
# so it works with any booth ID in WS tests.
_ws_auth = _admin_user_cookie


def _ws_booth(event_slug: str, language_code: str = "fr", language: str = "French") -> str:
    """Create a booth and return its ID. booth:join needs a well-formed booth ID, and
    broadcasts only reach members of a booth that exists in the database."""
    res = client.post(
        f"/api/events/{event_slug}/booths",
        json={"language_code": language_code, "room_id": 1, "language": language},
    )
    assert res.status_code in (200, 201), res.text
    return res.json()["booth_id"]


def _ws_ready(*sockets) -> None:
    """Wait until each socket is on the booth's broadcast list.

    The server looks the booth up in the database before registering a new socket,
    so a socket can miss a join broadcast sent right after it connects. Any reply
    to a message means the socket is registered.
    """
    for ws in sockets:
        ws.send_text(json.dumps({"type": "booth:ready-check"}))
        assert json.loads(ws.receive_text())["type"] == "booth:error"


# ── REST & page tests ─────────────────────────────────────────────────────────


def test_token_redactor_handles_combined_request_line():
    import logging

    from fastapi_app import _UvicornTokenRedactor

    # Combined string shape (e.g. httptools protocol)
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s"',
        args=("127.0.0.1:1234", "GET /embed/test-event/en?token=secretjwt123 HTTP/1.1"),
        exc_info=None,
    )
    _UvicornTokenRedactor().filter(record)
    output = record.getMessage()
    assert "secretjwt123" not in output
    assert "[REDACTED]" in output


def test_token_redactor_handles_split_args():
    import logging

    from fastapi_app import _UvicornTokenRedactor

    # Split string shape (e.g. h11 protocol)
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "GET", "/embed/test-event/en?token=secretjwt123", "1.1", 200),
        exc_info=None,
    )
    _UvicornTokenRedactor().filter(record)
    output = record.getMessage()
    assert "secretjwt123" not in output
    assert "[REDACTED]" in output


def test_token_redactor_handles_legacy_api_query_credentials():
    import logging

    from fastapi_app import _UvicornTokenRedactor

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg="GET /api/events/demo/booths?access_token=secretjwt123&room_id=1",
        args=(),
        exc_info=None,
    )
    _UvicornTokenRedactor().filter(record)
    output = record.getMessage()
    assert "secretjwt123" not in output
    assert "[REDACTED]" in output


def test_token_redactor_hides_overlay_join_code():
    import logging

    from fastapi_app import _UvicornTokenRedactor

    # OBS / vMix overlays carry the join code on every page load and session refresh.
    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "GET", "/overlay/demo/1/en/session?code=ROOM42", "1.1", 200),
        exc_info=None,
    )
    _UvicornTokenRedactor().filter(record)
    output = record.getMessage()
    assert "ROOM42" not in output
    assert "code=[REDACTED]" in output


def test_token_redactor_hides_internal_hook_secret():
    import logging

    from uvicorn.logging import AccessFormatter

    from fastapi_app import _UvicornTokenRedactor

    record = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:1234", "POST", "/internal/media-auth?key=hook-secret", "1.1", 204),
        exc_info=None,
    )
    _UvicornTokenRedactor().filter(record)
    output = record.getMessage()
    assert "hook-secret" not in output
    assert "key=[REDACTED]" in output
    formatted = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(record)
    assert "hook-secret" not in formatted
    assert "key=[REDACTED]" in formatted


def test_healthz_ok():
    res = client.get("/healthz")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True
    assert body["server"] == "fastapi"
    assert "mediamtx_ok" in body
    assert "aiortc_available" not in body


def test_home_renders_home_page():
    res = client.get("/")
    assert res.status_code == 200, res.text
    assert b"VoxBento" in res.content


REPO_ROOT = Path(__file__).resolve().parent.parent
HOME_TEMPLATES = ("portal/templates/home.html", "portal/templates/_demo_modal.html")
HOME_SCRIPTS = ("portal/static/js/home.js", "portal/static/js/demo-player.js")
# Classes on the home page that no stylesheet styles: Tailwind's ``group`` marker, hooks the
# scripts look up, and names no stylesheet has ever defined (the Tailwind CDN skipped them too).
HOME_UNSTYLED_CLASSES = {
    "group",
    "hero-check",
    "mobile-nav-link",
    "animate-fade-in-up",
    "animate-float",
    "brutal-btn-secondary",
    "demo-lang-btn",
    "hero-lang-row",
    "live-demo__field-body",
}


def css_class_selector(name: str) -> str:
    """The selector Tailwind writes for a class name, escaped the way its compiled CSS has it."""
    escaped = "".join(
        "\\2c " if char == "," else char if char.isalnum() or char in "_-" else f"\\{char}" for char in name
    )
    if name[0].isdigit():
        escaped = f"\\3{name[0]} {escaped[1:]}"
    return f".{escaped}"


# A class attribute, double- or single-quoted. Its value may hold Jinja tags, and quotes inside
# a tag do not end the attribute.
CLASS_ATTRIBUTE = re.compile(
    r"""
    (?<![\w:-]) class \s* = \s*
    (?:
        " ( (?: \{\{.*?\}\} | \{%.*?%\} | \{\#.*?\#\} | [^"{] | \{(?![{%\#]) )* ) "
      | ' ( (?: \{\{.*?\}\} | \{%.*?%\} | \{\#.*?\#\} | [^'{] | \{(?![{%\#]) )* ) '
    )
    """,
    re.VERBOSE | re.DOTALL,
)
JINJA_TAG = re.compile(r"\{\{(.*?)\}\}|\{%.*?%\}|\{#.*?#\}", re.DOTALL)
STRING_LITERAL = re.compile(r"\"[^\"]*\"|'[^']*'")
# Stand-ins for an {{ expression }} and a {% statement %} or {# comment #} while a class attribute
# is split into words.
EXPRESSION_MARK = "\x00"
STATEMENT_MARK = "\x01"
# Splits a conditional expression into its parts: output if condition else output if condition ...
CONDITIONAL_KEYWORD = re.compile(r"\b(if|else)\b")
# An output that is one quoted string (numbered \x02<n>\x03 by expression_classes), maybe in parentheses.
QUOTED_OUTPUT = re.compile(r"\s*\(?\s*\x02(\d+)\x03\s*\)?\s*")


def expression_classes(expression: str) -> set[str] | None:
    """The classes an ``{{ expression }}`` can render, or None when an output is not a quoted string.

    Reads ``'a'``, ``'a' if c``, ``'a' if c else 'b'`` and longer chains, skipping the conditions.
    Anything else that can be rendered (a variable, filter, call, ``~``, ``+``, ``%`` or ``format``)
    gives None, because its value cannot be known here. ``expression`` is the text between ``{{``
    and ``}}`` without whitespace-control markers.
    """
    literals = [literal.group(0)[1:-1] for literal in STRING_LITERAL.finditer(expression)]
    numbers = itertools.count()
    # Numbering the strings first keeps an "if" or "else" inside one from splitting the expression.
    masked = STRING_LITERAL.sub(lambda _: f"\x02{next(numbers)}\x03", expression)
    parts = CONDITIONAL_KEYWORD.split(masked)
    # parts alternate: output, keyword, condition or output, keyword, ... An output is the first
    # part and every part after an "else"; the part after an "if" is a condition.
    outputs = [parts[0]] + [part for keyword, part in zip(parts[1::2], parts[2::2]) if keyword == "else"]
    classes: set[str] = set()
    for output in outputs:
        quoted = QUOTED_OUTPUT.fullmatch(output)
        if quoted is None:
            return None
        classes.update(literals[int(quoted.group(1))].split())
    return classes


def template_classes(markup: str) -> set[str]:
    """Every class a template's class attributes can render, read the way Tailwind reads templates.

    Text outside Jinja tags and the quoted outputs of ``{{ }}`` expressions are class names, so both
    branches of an ``{% if %}`` or a conditional expression count; comments are skipped. Whitespace
    control (``{{-``, ``-}}``, ``{%-`` ...) strips the neighbouring whitespace as Jinja does.
    Raises ValueError, naming each attribute, when a class cannot be read: an expression whose
    output is not a quoted string (``{{ extra }}``), or a class name built from pieces
    (``bg-{{ color }}-500``). Tailwind compiles only class names written out in full.
    """
    classes: set[str] = set()
    problems: list[str] = []
    for attribute in CLASS_ATTRIBUTE.finditer(markup):
        value = attribute.group(1) if attribute.group(1) is not None else attribute.group(2)
        shown = " ".join(attribute.group(0).split())
        expressions: list[str] = []
        marked: list[str] = []
        position = 0
        trim_next = False
        for tag in JINJA_TAG.finditer(value):
            raw = tag.group(0)
            text = value[position : tag.start()]
            if trim_next:  # the previous tag ended with "-": no whitespace after it renders
                text = text.lstrip()
            if raw[2] == "-":  # this tag starts with "-": no whitespace before it renders
                text = text.rstrip()
            marked.append(text)
            trim_next = raw[-3] == "-"
            if tag.group(1) is not None:
                expression = tag.group(1)
                expression = expression[1:] if expression[:1] in ("-", "+") else expression
                expression = expression[:-1] if trim_next else expression
                expressions.append(expression)
                marked.append(EXPRESSION_MARK)
            else:  # {% %} and {# #} render nothing themselves, but text either side can still meet
                marked.append(STATEMENT_MARK)
            position = tag.end()
        marked.append(value[position:].lstrip() if trim_next else value[position:])

        for word in "".join(marked).split():
            # Each piece renders as a unit; the pieces of a word are separated by {% %} or {# #} tags.
            pieces = word.split(STATEMENT_MARK)
            filled = [piece for piece in pieces if piece]
            # An expression's output touching other text or output, or text before or after an
            # {% if %} touching the text inside it, renders as a single class name made of both.
            glued_to_output = any(EXPRESSION_MARK in piece and piece != EXPRESSION_MARK for piece in filled)
            glued_across_tags = len(filled) > 1 and bool(pieces[0] or pieces[-1])
            if glued_to_output or glued_across_tags:
                problems.append(f"{shown}: builds a class name from pieces")
            else:
                classes.update(piece for piece in filled if piece != EXPRESSION_MARK)

        for expression in expressions:
            rendered = expression_classes(expression)
            if rendered is None:
                problems.append(f"{shown}: {{{{ {expression.strip()} }}}} is not a quoted string")
            else:
                classes.update(rendered)
    if problems:
        raise ValueError(
            "This test cannot read every class in these attributes, so it cannot check that they are styled:\n  "
            + "\n  ".join(dict.fromkeys(problems))
            + "\nWrite each class out as a quoted string, e.g. {{ 'bg-red-500' if error else 'bg-blue-500' }},"
            " so Tailwind compiles it and this test checks it."
        )
    return classes


def home_page_classes() -> set[str]:
    """Every class the home page's markup uses or its scripts add, remove or toggle."""
    classes: set[str] = set()
    for template in HOME_TEMPLATES:
        markup = (REPO_ROOT / template).read_text(encoding="utf-8")
        try:
            classes.update(template_classes(markup))
        except ValueError as error:
            raise ValueError(f"{template}: {error}") from error
    for script in HOME_SCRIPTS:
        source = (REPO_ROOT / script).read_text(encoding="utf-8")
        arguments = re.findall(r"classList\.(?:add|remove|toggle|replace)\(([^)]*)\)", source)
        arguments += re.findall(r"Tokens\s*=\s*\[([^\]]*)\]", source)
        for argument in arguments:
            classes.update(re.findall(r"[\"']([^\"']+)[\"']", argument))
    return classes


def test_home_page_does_not_load_the_tailwind_cdn():
    """The home page serves its Tailwind utilities from a static file, linked last (#244)."""
    res = client.get("/")

    assert res.status_code == 200, res.text
    assert "cdn.tailwindcss.com" not in res.text
    assert "tailwind.config" not in res.text
    head = res.text.split("</head>", 1)[0]
    stylesheets = re.findall(r'<link rel="stylesheet" href="([^"]+)"', head)
    # The CDN inserted its styles after every stylesheet, so the compiled file keeps that place.
    assert "/static/css/home-utilities.css?" in stylesheets[-1]


def home_page_stylesheets() -> list[str]:
    """The static paths of the stylesheets home.html links, in order."""
    markup = (REPO_ROOT / "portal/templates/home.html").read_text(encoding="utf-8")
    return re.findall(r"<link rel=\"stylesheet\" href=\"\{\{ url_for\('static', path='([^']+)'\)", markup)


def home_page_css() -> str:
    """The text of every stylesheet home.html links."""
    return "".join((REPO_ROOT / "portal/static" / path).read_text(encoding="utf-8") for path in home_page_stylesheets())


def unstyled_classes(classes: set[str], css: str) -> list[str]:
    """The classes no rule in ``css`` styles, apart from the known unstyled ones."""
    return sorted(
        name
        for name in classes - HOME_UNSTYLED_CLASSES
        if not re.search(re.escape(css_class_selector(name)) + r"(?![\w\\-])", css)
    )


def test_every_home_page_class_has_a_style():
    """A class added to the home page without regenerating home-utilities.css would do nothing."""
    unstyled = unstyled_classes(home_page_classes(), home_page_css())

    assert "css/home-utilities.css" in home_page_stylesheets()
    assert not unstyled, f"Regenerate portal/static/css/home-utilities.css (see its header) for: {unstyled}"


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<p class="p-4 mt-2">', {"p-4", "mt-2"}),
        ("<p class='p-4 mt-2'>", {"p-4", "mt-2"}),
        ("<p class=\"p-4 {{ 'bg-brand-600' if on else 'bg-white' }}\">", {"p-4", "bg-brand-600", "bg-white"}),
        ('<p class="p-4 {% if on %}ring-2{% else %}ring-0{% endif %}">', {"p-4", "ring-2", "ring-0"}),
        ('<p class="{{ "a b" if on }}">', {"a", "b"}),
        ("<p class='{{ \"shadow\" if on }} p-4'>", {"shadow", "p-4"}),
        ('<p class="p-4 {# not mt-8 #}">', {"p-4"}),
        ("<p class=\"{{ 'bg-white' if theme == 'light' else 'bg-black' }}\">", {"bg-white", "bg-black"}),
        ('<p class="p-4\n   {% if on %}\n   mt-2\n   {% endif %}">', {"p-4", "mt-2"}),
        ('<p data-class="not-a-class" class="p-4">', {"p-4"}),
        ("<p class=\"{{ 'ring-2' if on }}\">", {"ring-2"}),
        ("<p class=\"{{ 'a' if x else 'b' if y else 'c' }}\">", {"a", "b", "c"}),
        ("<p class=\"{{ ('p-4' if on else '') }}\">", {"p-4"}),
        ("<p class=\"{{ 'bg-white' if 'dark' not in theme else 'bg-black' }}\">", {"bg-white", "bg-black"}),
        ("<p class=\"{{ 'if-else' if on else 'else-if' }}\">", {"if-else", "else-if"}),
        ("<p class=\"{{- 'p-4' -}}\">", {"p-4"}),
        ('<p class="p-4 {%- if on %} ring-2{% endif %}">', {"p-4", "ring-2"}),
        ('<p class="{% if on -%}\n  ring-2\n{%- endif %} p-4">', {"ring-2", "p-4"}),
    ],
)
def test_template_classes_reads_html_and_jinja(markup: str, expected: set[str]):
    """Class names written in HTML or inside Jinja tags are all found, so none escapes the style check."""
    assert template_classes(markup) == expected


@pytest.mark.parametrize(
    ("markup", "reason"),
    [
        ('<p class="{{ extra }} mt-2">', "{{ extra }} is not a quoted string"),
        ("<p class=\"{{ extra|default('') }}\">", "{{ extra|default('') }} is not a quoted string"),
        ("<p class=\"{{ 'ring-2' if on else extra }}\">", "{{ 'ring-2' if on else extra }} is not a quoted string"),
        ("<p class=\"{{ 'bg-' ~ color }}\">", "is not a quoted string"),
        ("<p class=\"{{ 'bg-' + color }}\">", "is not a quoted string"),
        ("<p class=\"{{ 'bg-%s-500' % color }}\">", "is not a quoted string"),
        ("<p class=\"{{ 'bg-{}-500'.format(color) }}\">", "is not a quoted string"),
        ('<p class="{% for c in classes %}{{ c }}{% endfor %}">', "{{ c }} is not a quoted string"),
        ('<p class="bg-{{ color }}-500">', "builds a class name from pieces"),
        ('<p class="p-4 text-{% if big %}lg{% else %}sm{% endif %}">', "builds a class name from pieces"),
        ("<p class=\"{{ 'p-4' }}{{ 'mt-2' }}\">", "builds a class name from pieces"),
        # Whitespace control removes the space between two classes, gluing them into one.
        ("<p class=\"p-4 {{- 'ring-2' }}\">", "builds a class name from pieces"),
        ("<p class=\"{{ 'ring-2' -}} p-4\">", "builds a class name from pieces"),
        ('<p class="p-4 {%- if on -%} ring-2{% endif %}">', "builds a class name from pieces"),
        ('<p class="p-4 {#- note -#} mt-2">', "builds a class name from pieces"),
    ],
)
def test_template_classes_rejects_classes_it_cannot_read(markup: str, reason: str):
    """A class whose name is unknown or assembled at render time fails, naming the attribute and why."""
    with pytest.raises(ValueError) as error:
        template_classes(markup)

    assert f"{markup[3:-1]}: " in str(error.value)
    assert reason in str(error.value)


def test_style_check_reports_a_class_inside_a_jinja_expression():
    """A Jinja-rendered class missing from home-utilities.css fails the check, as a plain one does."""
    markup = "<div class=\"bg-brand-600 {{ 'mt-[13px]' if wide else 'hidden' }}\"></div>"

    assert unstyled_classes(template_classes(markup), home_page_css()) == ["mt-[13px]"]


def test_interpreter_booth_requires_auth():
    """Unauthenticated /interpreter/ requests redirect to login."""
    res = client.get("/interpreter/myevent/1/en", follow_redirects=False)
    assert res.status_code == 303
    assert "/login" in res.headers["location"]


def test_interpreter_booth_page_renders():
    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    assert b"myevent-1-en" in res.content


def test_interpreter_booth_jitsi_url_uses_base_url():
    """Jitsi URL in the booth page must use the configured base URL, not
    a hard-coded http:// scheme, to avoid mixed-content on HTTPS deployments."""
    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    from portal.config import settings
    from portal.utils import _make_jitsi_url

    expected = _make_jitsi_url(settings.effective_jitsi_base_url, settings.default_jitsi_room)
    assert expected.encode() in res.content
    assert b"<option value='jitsi'>" in res.content


def test_make_jitsi_url_bare_room():
    """Bare room name is prefixed with the base URL."""
    from portal.utils import _make_jitsi_url

    assert _make_jitsi_url("http://localhost:8080", "my-room") == "http://localhost:8080/my-room"


def test_make_jitsi_url_full_url_unchanged():
    """A full URL stored in DEFAULT_JITSI_ROOM must not be double-prefixed."""
    from portal.utils import _make_jitsi_url

    full = "https://meet.jit.si/test-stage-room"
    assert _make_jitsi_url("http://localhost:8080", full) == full


def test_interpreter_booth_jitsi_domain_matches_base_url_host():
    """data-jitsi-domain must equal the host of the effective Jitsi base URL.

    When JITSI_BASE_URL overrides the scheme/host, the JS validation in
    joinMonitoringFeed() compares meetingUrl.host against data-jitsi-domain.
    If they differ the user's own pre-filled URL is rejected.
    """
    from urllib.parse import urlparse

    from portal.config import settings

    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    expected_host = urlparse(settings.effective_jitsi_base_url).netloc
    assert f"data-jitsi-domain='{expected_host}'".encode() in res.content


def test_interpreter_booth_relay_attr_is_empty_when_unconfigured():
    """A booth with no relay must ship an empty attribute, not the string "None".

    Jinja's ``default("")`` substitutes for an undefined name only, so an explicit
    None reaches the page as "None". interpreter-booth.js reads the attribute as
    ``dataset.relayWhepUrl || ''``, where "None" is truthy, so the relay branch runs
    on a booth that has no relay.
    """
    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    assert b"data-relay-whep-url='None'" not in res.content
    assert b"data-relay-whep-url=''" in res.content


@pytest.mark.parametrize(
    ("source", "mode", "label"),
    [
        ("jitsi_bot", "whip", "meeting feed"),
        ("program_ingest", "whip", "audio desk"),
        ("program_ingest", "rtmps", "encoder"),
        ("program_ingest", "rtmps_relay", "encoder"),
    ],
)
def test_interpreter_monitors_room_floor(source, mode, label):
    import anyio

    from portal.database import create_booth, create_event, create_room, get_session

    async def configure_room():
        async with get_session() as session:
            event = await create_event(session, slug="conference", display_name="Conference")
            room = await create_room(session, event_id=event.id, display_name="Main")
            room.floor_source = source
            room.meeting_agent_enabled = source == "jitsi_bot"
            if label == "audio desk":
                room.program_session_secret_hash = "configured"
            elif label == "encoder":
                room.program_key_hash = "configured"
            room.program_ingest_mode = mode
            await create_booth(session, event_id=event.id, room_id=room.id, language_code="fr", language_name="French")
            await session.commit()

    anyio.run(configure_room)
    res = client.get("/interpreter/conference/1/fr", cookies=_interpreter_cookie("conference", "fr"))
    assert res.status_code == 200
    assert f"<option value='floor' selected>Room floor audio ({label})</option>" in res.text
    if mode == "whip":
        assert "/conference/1/floor/whep?monitor=1'" in res.text
    else:
        assert "/conference/1/floor/?muted=false'" in res.text


def test_interpreter_booth_status_changes_are_announced():
    """Connection, broadcast and handover changes must reach screen readers.

    The handover request is otherwise only a flashing button colour, and booth
    errors need to interrupt, so they use an alert rather than a status.
    """
    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    assert b"<span id='connection-status' class='status-badge' role='status'>" in res.content
    assert b"<span id='live-badge' class='live-badge off' role='status'>" in res.content
    assert b"<span id='handover-announcer' class='sr-only' role='status'></span>" in res.content
    assert b"<p id='error-banner' class='error-banner' role='alert'></p>" in res.content


def test_auth_token_no_password():
    """When BOOTH_ACCESS_TOKEN is empty, any (or empty) token grants a JWT."""
    res = client.post("/api/auth/token", json={"token": ""})
    assert res.status_code == 200, res.text
    body = res.json()
    assert "access_token" in body
    assert body["token_type"] == "bearer"


def test_ingest_status_endpoint():
    res = client.get("/api/interpreter/status/some-channel")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["channel_id"] == "some-channel"
    assert body["state"] == "mediamtx"
    assert "reachable" in body


# ── WebSocket protocol tests ──────────────────────────────────────────────────


def test_ws_join_receives_joined_and_state():
    booth_id = _ws_booth("wstest")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Alice",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "ws-test-booth-audio",
                }
            )
        )
        msg1 = json.loads(ws.receive_text())
        msg2 = json.loads(ws.receive_text())

    types = {msg1["type"], msg2["type"]}
    assert "booth:joined" in types
    assert "booth:state" in types

    joined = msg1 if msg1["type"] == "booth:joined" else msg2
    assert "participant_id" in joined
    assert "state" in joined


def test_ws_role_recheck_is_throttled():
    from unittest.mock import AsyncMock, patch

    from portal.roles import EVENT_OWNER

    with (
        patch(
            "portal.websockets.handlers.resolve_booth_role",
            new=AsyncMock(return_value=EVENT_OWNER),
        ) as resolve_role,
        patch("portal.websockets.handlers._monotonic", return_value=0.0),
    ):
        with client.websocket_connect(
            "/ws/booth/throttle-test-booth",
            cookies=_ws_auth(),
        ) as ws:
            ws.send_text(json.dumps({"type": "unknown"}))
            assert json.loads(ws.receive_text())["type"] == "booth:error"

            ws.send_text(json.dumps({"type": "unknown"}))
            assert json.loads(ws.receive_text())["type"] == "booth:error"

    # One initial resolution; neither message triggers a recheck.
    assert resolve_role.await_count == 1


def test_ws_role_change_closes_connection():
    from unittest.mock import AsyncMock, patch

    from fastapi import WebSocketDisconnect

    from portal.roles import EVENT_OWNER, INTERPRETER

    clock = iter([0.0, 6.0])

    def fake_monotonic():
        return next(clock, 6.0)

    with (
        patch(
            "portal.websockets.handlers.resolve_booth_role",
            new=AsyncMock(side_effect=[EVENT_OWNER, INTERPRETER]),
        ) as resolve_role,
        patch(
            "portal.websockets.handlers._monotonic",
            side_effect=fake_monotonic,
        ),
    ):
        with client.websocket_connect(
            "/ws/booth/role-change-test-booth",
            cookies=_ws_auth(),
        ) as ws:
            ws.send_text(json.dumps({"type": "unknown"}))
            with pytest.raises(WebSocketDisconnect) as exc_info:
                ws.receive_text()
            assert exc_info.value.code == 4003

    assert resolve_role.await_count == 2


def test_ws_role_recheck_database_error_keeps_connection_open():
    from unittest.mock import AsyncMock, patch

    from portal.roles import EVENT_OWNER

    clock = iter([0.0, 6.0, 12.0])

    def fake_monotonic():
        return next(clock, 12.0)

    with (
        patch(
            "portal.websockets.handlers.resolve_booth_role",
            new=AsyncMock(
                side_effect=[
                    EVENT_OWNER,
                    RuntimeError("temporary database failure"),
                    EVENT_OWNER,
                ]
            ),
        ) as resolve_role,
        patch(
            "portal.websockets.handlers._monotonic",
            side_effect=fake_monotonic,
        ),
    ):
        with client.websocket_connect(
            "/ws/booth/role-db-error-test-booth",
            cookies=_ws_auth(),
        ) as ws:
            ws.send_text(json.dumps({"type": "unknown"}))
            assert json.loads(ws.receive_text())["type"] == "booth:error"

            ws.send_text(json.dumps({"type": "unknown"}))
            assert json.loads(ws.receive_text())["type"] == "booth:error"

    assert resolve_role.await_count == 3


def test_ws_join_without_language_and_unconfigured_booth_returns_error():
    """If neither the client specifies a language nor the booth exists in DB, join must error."""
    with client.websocket_connect("/ws/booth/unknown-booth", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "NoLangUser",
                    "role": "interpreter",
                    "channel_id": "unknown-booth-audio",
                }
            )
        )
        msg = json.loads(ws.receive_text())
        assert msg["type"] == "booth:error"
        assert "Language must be specified" in msg["message"]


def test_ws_join_uses_db_booth_language_when_unspecified():
    """If the client does not specify language in join, it should inherit the resolved booth language."""
    booth_id = _ws_booth("japan", "ja", "Japanese")
    with patch("portal.websockets.handlers.get_booth_language_name", new=AsyncMock(return_value="Japanese")):
        with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
            ws.send_text(
                json.dumps(
                    {
                        "type": "booth:join",
                        "display_name": "Kenji",
                        "role": "interpreter",
                        "channel_id": "japan-booth-audio",
                    }
                )
            )
            msg1 = json.loads(ws.receive_text())
            assert msg1.get("type") != "booth:error", f"Unexpected error: {msg1.get('message')}"
            msg2 = json.loads(ws.receive_text())
            joined = msg1 if msg1["type"] == "booth:joined" else msg2
            assert joined["type"] == "booth:joined"
            assert joined["state"]["language"] == "Japanese"


def test_ws_broadcast_unlock_rejected_when_language_unconfigured():
    """Authorized coordinator cannot unlock broadcast if booth language is unconfigured."""
    with client.websocket_connect("/ws/booth/unknown-unlock-booth", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", "unlocked": True}))
        msg = json.loads(ws.receive_text())
        assert msg["type"] == "booth:error"
        assert "Language must be specified or configured for this booth." in msg["message"]


def test_ws_join_rejected_without_session():
    """WebSocket join must be rejected when no session cookie is present."""
    with client.websocket_connect("/ws/booth/no-session-booth") as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Hacker",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "no-session-audio",
                }
            )
        )
        msg = json.loads(ws.receive_text())
    assert msg["type"] == "booth:error"
    assert "No role" in msg["message"]


@pytest.mark.parametrize(
    ("booth_id", "room_id"),
    [("roomcheck-1-fr", 2), ("roomcheck-0-fr", 1)],
)
def test_ws_join_rejects_room_id_not_matching_booth(booth_id, room_id):
    """A room_id that disagrees with the booth ID must not create the booth in another room (#975)."""
    from portal.globals import booths

    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps({"type": "booth:join", "display_name": "Ana", "language": "French", "room_id": room_id})
        )
        msg = json.loads(ws.receive_text())

    assert msg == {"type": "booth:error", "request_type": "booth:join", "message": "room_id does not match this booth."}
    assert booths.get_booth_sync(booth_id) is None


@pytest.mark.parametrize(
    ("booth_id", "extra"),
    [
        ("not-a-booth", {}),
        ("not-a-booth", {"room_id": 1}),
        ("demo-1-english", {}),
    ],
)
def test_ws_join_rejects_malformed_booth_id(booth_id, extra):
    """Only an Admin socket can reach a malformed booth ID; joining it must not create a booth without an identity."""
    from portal.globals import booths

    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:join", "display_name": "Ana", "language": "French", **extra}))
        msg = json.loads(ws.receive_text())

    assert msg == {"type": "booth:error", "request_type": "booth:join", "message": "Invalid booth_id format."}
    assert booths.get_booth_sync(booth_id) is None


def test_ws_join_accepts_room_id_matching_booth():
    with client.websocket_connect("/ws/booth/roomcheck-1-it", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:join", "display_name": "Ana", "language": "Italian", "room_id": 1}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:joined"
    assert msg["state"]["room_id"] == 1
    assert msg["state"]["mediamtx_path"] == "roomcheck/1/it"


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("display_name", 123, "display_name must be a string."),
        ("display_name", "A" * 201, "display_name must not exceed 200 characters."),
        ("language", 5, "language must be a string."),
        ("language", None, "language must be a string."),
        ("language", False, "language must be a string."),
        ("language", "L" * 101, "language must not exceed 100 characters."),
        ("channel_id", ["x"], "channel_id must be a string."),
        ("channel_id", "c" * 201, "channel_id must not exceed 200 characters."),
        ("role", ["interpreter"], "role must be a string."),
        ("participant_id", ["x"], "participant_id must be a string."),
        ("participant_id", "p" * 65, "participant_id must not exceed 64 characters."),
        ("room_id", float("inf"), "room_id must be an integer."),
        ("room_id", 1.5, "room_id must be an integer."),
        ("room_id", True, "room_id must be an integer."),
        ("room_id", "1", "room_id must be an integer."),
    ],
    ids=[
        "display_name-not-string",
        "display_name-too-long",
        "language-not-string",
        "language-null",
        "language-false",
        "language-too-long",
        "channel_id-not-string",
        "channel_id-too-long",
        "role-not-string",
        "participant_id-not-string",
        "participant_id-too-long",
        "room_id-infinity",
        "room_id-float",
        "room_id-bool",
        "room_id-string",
    ],
)
def test_ws_join_rejects_invalid_fields(field, value, error):
    """An invalid booth:join field gets a booth:error, and the socket can still join afterwards."""
    booth_id = _ws_booth("joinvalidation")
    join = {
        "type": "booth:join",
        "display_name": "Grace",
        "role": "interpreter",
        "language": "French",
        "channel_id": "join-validation-audio",
    }
    with patch("portal.websockets.handlers.get_booth_language_name", new=AsyncMock(return_value="French")):
        with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
            ws.send_text(json.dumps({**join, field: value}))
            msg = json.loads(ws.receive_text())
            assert msg == {"type": "booth:error", "request_type": "booth:join", "message": error}

            ws.send_text(json.dumps(join))
            types = {json.loads(ws.receive_text())["type"], json.loads(ws.receive_text())["type"]}
            assert types == {"booth:joined", "booth:state"}


def test_ws_join_without_language_uses_booth_language():
    """An empty language still falls back to the booth's configured language."""
    booth_id = _ws_booth("joinfallback")
    with patch("portal.websockets.handlers.get_booth_language_name", new=AsyncMock(return_value="French")):
        with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
            ws.send_text(json.dumps({"type": "booth:join", "display_name": "Grace", "language": ""}))
            msg1 = json.loads(ws.receive_text())
            msg2 = json.loads(ws.receive_text())
    joined = msg1 if msg1["type"] == "booth:joined" else msg2
    assert joined["type"] == "booth:joined"
    assert joined["state"]["language"] == "French"


def _try_receive(ws, timeout: float) -> list:
    """Collect text messages for up to *timeout* seconds, so a socket that gets nothing cannot hang."""
    got: list = []
    stop = threading.Event()

    def _recv() -> None:
        try:
            while not stop.is_set():
                got.append(ws.receive_text())
        except Exception:
            pass

    t = threading.Thread(target=_recv, daemon=True)
    t.start()
    t.join(timeout=timeout)
    stop.set()
    return got


def test_ws_role_less_connection_receives_no_broadcasts():
    """An unauthorized (role-less) socket is refused a role and never receives private booth broadcasts (#809)."""
    booth_id = _ws_booth("roleless", "en", "English")
    channel = f"{booth_id}-audio"

    # A role-less socket: no session cookie, so the server grants it no booth role.
    with client.websocket_connect(f"/ws/booth/{booth_id}") as anon:
        anon.send_text(
            json.dumps(
                {"type": "booth:join", "display_name": "Hacker", "role": "interpreter",
                 "language": "English", "channel_id": channel}
            )
        )
        reply = json.loads(anon.receive_text())
        assert reply["type"] == "booth:error"
        assert "No role" in reply["message"]

        # An authorized interpreter joins the same booth and sends a chat, which broadcasts to members.
        # The authorized socket always gets messages, so its receives are read directly (no hang risk).
        with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as auth:
            auth.send_text(
                json.dumps(
                    {"type": "booth:join", "display_name": "Interpreter", "role": "interpreter",
                     "language": "English", "channel_id": channel}
                )
            )
            assert json.loads(auth.receive_text())["type"] == "booth:joined"
            assert json.loads(auth.receive_text())["type"] == "booth:state"
            auth.send_text(json.dumps({"type": "booth:chat", "body": "members only"}))
            assert json.loads(auth.receive_text())["type"] == "booth:chat"

        # The role-less socket received nothing beyond its own join error: no state, chat or handoff.
        # Its receive is bounded, since a socket that is correctly getting nothing would block forever.
        assert _try_receive(anon, 1.0) == []


def test_ws_join_then_leave_broadcasts_state():
    booth_id = _ws_booth("leavetest")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Bob",
                    "role": "interpreter",
                    "language": "German",
                    "channel_id": "leave-test-booth-audio",
                }
            )
        )
        # consume booth:joined + booth:state
        ws.receive_text()
        ws.receive_text()

        ws.send_text(json.dumps({"type": "booth:leave"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:state"


def test_ws_chat_message():
    booth_id = _ws_booth("chattest")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Charlie",
                    "role": "interpreter",
                    "language": "Spanish",
                    "channel_id": "chat-test-booth-audio",
                }
            )
        )
        ws.receive_text()  # booth:joined
        ws.receive_text()  # booth:state

        ws.send_text(json.dumps({"type": "booth:chat", "body": "Hello"}))
        chat_msg = json.loads(ws.receive_text())
        # there is also a booth:state broadcast; allow either order
        if chat_msg["type"] == "booth:state":
            chat_msg = json.loads(ws.receive_text())

    assert chat_msg["type"] == "booth:chat"
    assert "message" in chat_msg


def test_ws_invalid_json_returns_error():
    with client.websocket_connect("/ws/booth/json-err-booth", cookies=_ws_auth()) as ws:
        ws.send_text("not-valid-json")
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_unknown_message_type_returns_error():
    with client.websocket_connect("/ws/booth/unknown-msg-booth", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "something:weird"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_chat_before_join_returns_error():
    with client.websocket_connect("/ws/booth/no-join-chat-booth", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:chat", "body": "too early"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_set_active_before_join_returns_error():
    with client.websocket_connect("/ws/booth/no-join-sa-booth", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:set-active", "target_id": "nobody"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_set_active_missing_target_returns_error():
    booth_id = _ws_booth("samissing")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Dave",
                    "role": "interpreter",
                    "language": "Italian",
                    "channel_id": "sa-missing-booth-audio",
                }
            )
        )
        ws.receive_text()
        ws.receive_text()

        ws.send_text(json.dumps({"type": "booth:set-active"}))  # no target_id
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_update_state_active_interpreter():
    booth_id = _ws_booth("updstate")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Eve",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "upd-state-booth-audio",
                }
            )
        )
        ws.receive_text()  # booth:joined
        ws.receive_text()  # booth:state broadcast

        ws.send_text(json.dumps({"type": "booth:update-state", "mic_active": True}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:state"


def test_ws_disconnect_without_leave_auto_removes_participant():
    """Participant is cleaned up from registry when WS disconnects unexpectedly."""
    booth_id = _ws_booth("disc", "nl", "Dutch")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        client.post("/api/events/disc/booths", json={"language_code": "nl", "language": "Dutch"})
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Frank",
                    "role": "interpreter",
                    "language": "Dutch",
                    "channel_id": "disc-nl-audio",
                }
            )
        )
        ws.receive_text()  # booth:joined
        ws.receive_text()  # booth:state

    # After disconnect, state should have zero participants
    res = client.get("/api/events/disc/booths/nl/state")
    assert res.status_code == 200, res.text
    assert len(res.json()["participants"]) == 0


def test_ws_active_interpreter_can_set_active():
    """Active interpreter can call booth:set-active (targeting themselves).

    Uses a single WebSocket connection to avoid multi-connection message-ordering
    issues with TestClient. Permission logic is covered by test_booth_state.py;
    here we verify the WS protocol path produces a booth:state response.
    """
    booth_id = _ws_booth("selfactive")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Solo",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "self-active-booth-audio",
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state broadcast

        # Active interpreter sets themselves as active — success path
        ws.send_text(json.dumps({"type": "booth:set-active", "target_id": pid}))
        state_msg = json.loads(ws.receive_text())

    assert state_msg["type"] == "booth:state"
    assert state_msg["state"]["active_interpreter_id"] == pid


def test_ws_standby_cannot_set_mic_active():
    """Standby interpreter (not active) receives booth:error when trying to set mic_active."""
    booth_id = _ws_booth("standbyperm")
    # Use two connections: IntA (first-joined = active), IntB (standby)
    with (
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        # IntA joins first → becomes active; ws_b receives the broadcast immediately
        ws_a.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "A",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "standby-perm-audio",
                }
            )
        )
        joined_a = json.loads(ws_a.receive_text())
        if joined_a["type"] != "booth:joined":
            joined_a = json.loads(ws_a.receive_text())
        ws_a.receive_text()  # drain booth:state broadcast on ws_a
        ws_b.receive_text()  # drain booth:state broadcast from IntA joining (ws_b's queue)

        # IntB joins → is standby; ws_a gets a broadcast
        ws_b.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "B",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "standby-perm-audio",
                }
            )
        )
        joined_b = json.loads(ws_b.receive_text())
        if joined_b["type"] != "booth:joined":
            joined_b = json.loads(ws_b.receive_text())
        ws_b.receive_text()  # drain booth:state on ws_b
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joined

        # IntB (standby) tries to set mic active → should get booth:error
        ws_b.send_text(json.dumps({"type": "booth:update-state", "mic_active": True}))
        err_msg = json.loads(ws_b.receive_text())

    assert err_msg["type"] == "booth:error"


def test_ws_standby_cannot_set_themselves_active():
    """Standby interpreter gets booth:error when naming themselves in booth:set-active."""
    from portal.globals import booths

    booth_id = _ws_booth("standbyself")
    with (
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        ws_a.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "A",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "standby-self-active-audio",
                }
            )
        )
        joined_a = json.loads(ws_a.receive_text())
        if joined_a["type"] != "booth:joined":
            joined_a = json.loads(ws_a.receive_text())
        ws_a.receive_text()  # drain booth:state broadcast on ws_a
        ws_b.receive_text()  # drain booth:state broadcast from IntA joining

        ws_b.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "B",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "standby-self-active-audio",
                }
            )
        )
        joined_b = json.loads(ws_b.receive_text())
        if joined_b["type"] != "booth:joined":
            joined_b = json.loads(ws_b.receive_text())
        ws_b.receive_text()  # drain booth:state on ws_b
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joined

        ws_b.send_text(json.dumps({"type": "booth:set-active", "target_id": joined_b["participant_id"]}))
        err_msg = json.loads(ws_b.receive_text())
        # Read the live booth while both sockets are still joined.
        active_after = booths.get_booth_sync(booth_id).active_interpreter_id

    assert err_msg["type"] == "booth:error"
    assert active_after == joined_a["participant_id"]


def test_ws_three_way_coordinator_flow():
    """Full 3-connection scenario: two interpreters + coordinator.

    Coordinator switches the active interpreter from A to B.
    Verifies the booth:state broadcast reflects the new active interpreter.
    All expected WS messages are drained to keep the test deterministic.
    """
    booth = _ws_booth("threeway")
    channel = f"{booth}-audio"

    def ws_join(ws, name, role, n_pending):
        """Send booth:join and drain deterministically.

        n_pending = number of booth:state messages already queued on this
        connection from other participants who joined earlier.
        After this call the connection's receive queue is empty.
        """
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": name,
                    "role": role,
                    "language": "French",
                    "channel_id": channel,
                }
            )
        )
        # Drain stale broadcasts from earlier joins
        for _ in range(n_pending):
            ws.receive_text()
        # Read booth:joined (may follow stale state if not fully drained; drain handles it)
        msg = json.loads(ws.receive_text())
        assert msg["type"] == "booth:joined", f"Expected booth:joined after draining {n_pending}; got {msg['type']}"
        pid = msg["participant_id"]
        ws.receive_text()  # drain booth:state broadcast from own join
        return pid

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_coord,
    ):
        _ws_ready(ws_a, ws_b, ws_coord)
        # IntA joins (no pending for ws_a; ws_b + ws_coord each queue 1 state msg)
        ws_join(ws_a, "IntA", "interpreter", n_pending=0)

        # IntB joins (1 pending from IntA's join; ws_a + ws_coord queue 1 more)
        pid_b = ws_join(ws_b, "IntB", "interpreter", n_pending=1)
        ws_a.receive_text()  # booth:state broadcast to ws_a when IntB joined

        # Coordinator joins (2 pending from IntA + IntB joins; ws_a + ws_b queue 1 more)
        _pid_coord = ws_join(ws_coord, "Coord", "room_coordinator", n_pending=2)
        ws_a.receive_text()  # booth:state broadcast to ws_a when coordinator joined
        ws_b.receive_text()  # booth:state broadcast to ws_b when coordinator joined

        # All queues are empty. Coordinator sets IntB as active.
        ws_coord.send_text(json.dumps({"type": "booth:set-active", "target_id": pid_b}))

        # All three connections receive the broadcast; consume all to keep test clean
        state_on_coord = json.loads(ws_coord.receive_text())
        ws_a.receive_text()
        ws_b.receive_text()

    assert state_on_coord["type"] == "booth:state", (
        f"Expected booth:state after set-active, got {state_on_coord['type']}"
    )
    assert state_on_coord["state"]["active_interpreter_id"] == pid_b


def test_ws_full_flow_join_update_chat_leave():
    """Single-connection end-to-end flow: join → update-state → chat → leave."""
    booth_id = _ws_booth("e2eflow")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        # 1. Join
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "E2E",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "e2e-flow-audio",
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        assert joined["type"] == "booth:joined"
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state

        # 2. Update state (active interpreter can set mic_active)
        ws.send_text(json.dumps({"type": "booth:update-state", "mic_active": True}))
        state_msg = json.loads(ws.receive_text())
        assert state_msg["type"] == "booth:state"
        active_p = next((p for p in state_msg["state"]["participants"] if p["participant_id"] == pid), None)
        assert active_p is not None
        assert active_p["mic_active"] is True

        # 3. Chat — server sends booth:chat THEN booth:state (both must be drained)
        ws.send_text(json.dumps({"type": "booth:chat", "body": "E2E test message"}))
        msg_x = json.loads(ws.receive_text())
        msg_y = json.loads(ws.receive_text())
        # Normalise order (chat comes first in practice, but be defensive)
        if msg_x["type"] == "booth:state":
            msg_x, msg_y = msg_y, msg_x
        assert msg_x["type"] == "booth:chat"
        assert msg_x["message"]["body"] == "E2E test message"
        assert msg_y["type"] == "booth:state"

        # 4. Leave
        ws.send_text(json.dumps({"type": "booth:leave"}))
        leave_state = json.loads(ws.receive_text())

    assert leave_state["type"] == "booth:state"
    # After leave, participant is no longer in the booth
    participants = leave_state["state"]["participants"]
    assert all(p["participant_id"] != pid for p in participants)


def test_ws_auth_required_with_token(monkeypatch):
    """When BOOTH_ACCESS_TOKEN is set, a valid JWT is needed to use the API."""
    booth_id = _ws_booth("authtest", "en", "English")
    from portal.config import settings

    monkeypatch.setenv("BOOTH_ACCESS_TOKEN", "secret-test-token")
    monkeypatch.setattr(settings, "booth_access_token", "secret-test-token")
    # When the provided token matches BOOTH_ACCESS_TOKEN, the endpoint issues a JWT.
    res = client.post("/api/auth/token", json={"token": "secret-test-token"})
    assert res.status_code == 200, res.text
    jwt_token = res.json()["access_token"]

    # WebSocket WITHOUT a token should be rejected (closed with code 4001).
    with client.websocket_connect(f"/ws/booth/{booth_id}") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            _expect_refusal(ws)
        assert exc_info.value.code == 4001

    # WebSocket WITH a valid JWT should be accepted.
    with client.websocket_connect(f"/ws/booth/{booth_id}?token={jwt_token}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "AuthUser",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "auth-test-audio",
                }
            )
        )
        msg = json.loads(ws.receive_text())
        assert msg["type"] in ("booth:joined", "booth:state")

    # A wrong access token should be rejected by the token endpoint.
    res_bad = client.post("/api/auth/token", json={"token": "wrong-password"})
    assert res_bad.status_code == 401


def test_ws_auth_invalid_token_fails_fast(monkeypatch):
    """When ?token= is provided but invalid, connection is rejected even with valid cookies, regardless of flag."""
    from fastapi.websockets import WebSocketDisconnect

    # Test with flag OFF
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/booth/auth-test?token=invalid-token", cookies=_ws_auth()) as ws:
            ws.receive_text()
    assert exc_info.value.code == 4001

    # Test with flag ON
    from portal.config import settings

    monkeypatch.setattr(settings, "booth_access_token", "secret-test-token")
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/booth/auth-test?token=invalid-token", cookies=_ws_auth()) as ws:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_ws_auth_valid_generic_token_without_cookie_rejected(monkeypatch):
    """A cryptographically valid API token with no role falls back to the cookie.
    If no cookie is present, it must cleanly reject the connection."""
    from portal.config import settings

    monkeypatch.setattr(settings, "booth_access_token", "secret-test-token")
    from fastapi.websockets import WebSocketDisconnect

    # Get a valid API token (which has no role claims)
    res = client.post("/api/auth/token", json={"token": "secret-test-token"})
    assert res.status_code == 200, res.text
    jwt_token = res.json()["access_token"]

    # Connect with the valid API token but NO cookie
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/booth/auth-test?token={jwt_token}") as ws:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_ws_auth_cookie_bola_rejected(monkeypatch):
    """A valid cookie for one booth cannot be used to connect to a different booth (BOLA)."""
    from portal.config import settings

    monkeypatch.setattr(settings, "booth_access_token", "secret-test-token")
    from fastapi.websockets import WebSocketDisconnect

    # Valid cookie for 'other-booth'
    cookie = _interpreter_cookie("other-booth", "en")

    # Connecting to 'target-booth' should reject with 4003
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/booth/target-booth-en", cookies=cookie) as ws:
            ws.receive_text()
    assert exc_info.value.code == 4003


def test_ws_auth_cswsh_protection(monkeypatch):
    """If Origin header is present and mismatches settings.public_base_url, reject."""
    booth_id = _ws_booth("authtest", "en", "English")
    from fastapi.websockets import WebSocketDisconnect

    from portal.config import settings

    monkeypatch.setattr(settings, "booth_access_token", "secret-test-token")
    monkeypatch.setattr(settings, "public_base_url", "https://voxbento.com")

    # Mismatched origin
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/booth/{booth_id}", cookies=_ws_auth(), headers={"Origin": "https://evil.com"}
        ) as ws:
            ws.receive_text()
    assert exc_info.value.code == 4003

    # Matching origin
    with client.websocket_connect(
        f"/ws/booth/{booth_id}", cookies=_ws_auth(), headers={"Origin": "https://voxbento.com"}
    ) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "AuthUser",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "auth-test-audio",
                }
            )
        )
        msg = json.loads(ws.receive_text())
        assert msg["type"] in ("booth:joined", "booth:state")


def test_ws_coordinator_can_switch_active_interpreter():
    """Coordinator assigns a second interpreter as active; state broadcast reflects the change."""
    booth_id = _ws_booth("switchbooth")
    with (
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws_coord,
    ):
        _ws_ready(ws_a, ws_coord)
        # Interpreter A joins
        ws_a.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "IntA",
                    "role": "interpreter",
                    "language": "French",
                    "channel_id": "switch-booth-audio",
                }
            )
        )
        joined_a = json.loads(ws_a.receive_text())
        if joined_a["type"] != "booth:joined":
            joined_a = json.loads(ws_a.receive_text())
        pid_a = joined_a["participant_id"]
        ws_a.receive_text()  # booth:state broadcast

        # Coordinator joins; IntA gets a state broadcast
        ws_coord.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Coord",
                    "role": "room_coordinator",
                    "language": "French",
                    "channel_id": "switch-booth-audio",
                }
            )
        )
        joined_coord = json.loads(ws_coord.receive_text())
        if joined_coord["type"] != "booth:joined":
            joined_coord = json.loads(ws_coord.receive_text())
        ws_coord.receive_text()  # booth:state on coord side
        ws_a.receive_text()  # booth:state broadcast to IntA when coord joins

        # Coordinator sets IntA as active
        ws_coord.send_text(json.dumps({"type": "booth:set-active", "target_id": pid_a}))
        # Drain responses until we find a booth:state with active_interpreter_id set
        state_msg = None
        for _ in range(3):
            raw = ws_coord.receive_text()
            msg = json.loads(raw)
            if msg["type"] == "booth:state":
                state_msg = msg
                break

    assert state_msg is not None, "Expected a booth:state after set-active"
    assert state_msg["state"]["active_interpreter_id"] == pid_a


# ── WebSocket handoff / broadcast-unlock tests ───────────────────────────────


def _ws_join(ws, display_name: str, role: str, language: str, channel_id: str) -> tuple[str, dict]:
    """Join a booth websocket and return (participant_id, initial_state).

    The server sends booth:joined + booth:state; order is normalised here.
    """
    ws.send_text(
        json.dumps(
            {
                "type": "booth:join",
                "display_name": display_name,
                "role": role,
                "language": language,
                "channel_id": channel_id,
            }
        )
    )
    msg1 = json.loads(ws.receive_text())
    msg2 = json.loads(ws.receive_text())

    joined = msg1 if msg1["type"] == "booth:joined" else msg2
    state_msg = msg2 if msg1["type"] == "booth:joined" else msg1
    assert joined["type"] == "booth:joined"
    assert state_msg["type"] == "booth:state"
    return joined["participant_id"], state_msg["state"]


@pytest.mark.parametrize(
    ("raw_frame", "expected_error"),
    [
        ("[]", "Message must be a JSON object."),
        ("null", "Message must be a JSON object."),
        ("0", "Message must be a JSON object."),
        ("true", "Message must be a JSON object."),
        ('"hello"', "Message must be a JSON object."),
        ("{}", "Unknown message type: "),
        ("{oops", "Invalid JSON."),
    ],
)
def test_ws_invalid_frame_keeps_active_interpreter_connected(raw_frame: str, expected_error: str):
    booth_id = _ws_booth("shapetest", "en", "English")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        participant_id, initial_state = _ws_join(ws, "Alice", "interpreter", "English", f"{booth_id}-audio")
        assert initial_state["active_interpreter_id"] == participant_id

        ws.send_text(raw_frame)
        assert json.loads(ws.receive_text()) == {"type": "booth:error", "message": expected_error}

        ws.send_text(json.dumps({"type": "booth:chat", "body": "Still connected"}))
        responses = [json.loads(ws.receive_text()), json.loads(ws.receive_text())]
        assert {message["type"] for message in responses} == {"booth:chat", "booth:state"}
        chat = next(message for message in responses if message["type"] == "booth:chat")
        state = next(message["state"] for message in responses if message["type"] == "booth:state")
        assert chat["message"]["body"] == "Still connected"
        assert state["active_interpreter_id"] == participant_id
        assert [person["participant_id"] for person in state["participants"]] == [participant_id]


@pytest.mark.parametrize(
    ("body", "expected_error"),
    [
        ("x" * 1001, "Message must not exceed 1000 characters."),
        (123, "Message body must be a string."),
        (["hi"], "Message body must be a string."),
    ],
    ids=["too-long", "number", "list"],
)
def test_ws_chat_rejects_invalid_body(body, expected_error: str):
    # One booth per case: chat history is kept in the shared in-memory registry.
    booth_id = _ws_booth(f"chatlimit{type(body).__name__}", "en", "English")
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        _ws_join(ws, "Alice", "interpreter", "English", f"{booth_id}-audio")

        ws.send_text(json.dumps({"type": "booth:chat", "body": body}))
        assert json.loads(ws.receive_text()) == {"type": "booth:error", "message": expected_error}

        # The rejected message is not stored, and a message at the limit still goes through.
        ws.send_text(json.dumps({"type": "booth:chat", "body": "y" * 1000}))
        responses = [json.loads(ws.receive_text()), json.loads(ws.receive_text())]
        assert {message["type"] for message in responses} == {"booth:chat", "booth:state"}
        state = next(message["state"] for message in responses if message["type"] == "booth:state")
        assert [message["body"] for message in state["chat_messages"]] == ["y" * 1000]


def test_ws_broadcast_unlock_authorized_user_can_toggle():
    """Authorized coordinator/admin session can toggle broadcast lock."""
    booth = _ws_booth("broadcastok", "en", "English")
    channel = "broadcastok/en"

    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        _pid, _state = _ws_join(ws, "Coord", "room_coordinator", "English", channel)

        ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", "unlocked": True}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:state"
    assert msg["state"]["broadcast_unlocked"] is True


@pytest.mark.parametrize("payload", [{"unlocked": "false"}, {"unlocked": 1}, {}])
def test_ws_broadcast_unlock_rejects_non_boolean(payload):
    """A non-boolean or missing unlocked value is rejected and leaves the booth as it was."""
    booth = _ws_booth("broadcastbad", "en", "English")
    channel = "broadcastbad/en"

    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        _pid, _state = _ws_join(ws, "Coord", "room_coordinator", "English", channel)

        ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", "unlocked": True}))
        assert json.loads(ws.receive_text())["state"]["broadcast_unlocked"] is True

        ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", **payload}))
        msg = json.loads(ws.receive_text())
        assert msg == {"type": "booth:error", "message": "unlocked must be a boolean."}

        # The booth is still live: a valid chat round-trip returns the unchanged state.
        ws.send_text(json.dumps({"type": "booth:chat", "body": "still live?"}))
        assert json.loads(ws.receive_text())["type"] == "booth:chat"
        state = json.loads(ws.receive_text())["state"]

    assert state["broadcast_unlocked"] is True


def test_ws_broadcast_unlock_interpreter_rejected():
    """Interpreter session cannot toggle broadcast lock."""
    client.post("/api/events/broadcastdeny/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    booth = "broadcastdeny-1-en"
    channel = "broadcastdeny/1/en"

    with client.websocket_connect(
        f"/ws/booth/{booth}",
        cookies=_interpreter_cookie("broadcastdeny", "en"),
    ) as ws:
        _pid, _state = _ws_join(ws, "Interp", "interpreter", "English", channel)

        ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", "unlocked": True}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"
    assert "Only Room Coordinators" in msg["message"]


_LISTENER_STATE_KEYS = {"booth_id", "event_slug", "room_id", "language_code", "broadcast_unlocked", "ingest_status"}


def test_ws_listener_notified_when_booth_goes_live():
    """A listener who connected before go-live is told when the booth goes live."""
    booth = "golive-1-fr"
    with client.websocket_connect(f"/ws/captions/{booth}", cookies=_ws_auth()) as listener:
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
            _ws_join(ws, "Eve", "interpreter", "French", f"{booth}-audio")
            before = json.loads(listener.receive_text())

            ws.send_text(json.dumps({"type": "booth:update-state", "mic_active": True, "ingest_connected": True}))
            ws.receive_text()
            live = json.loads(listener.receive_text())

    assert before["type"] == "booth:state"
    assert before["state"]["ingest_status"] == "disconnected"
    assert live["type"] == "booth:state"
    assert live["state"]["ingest_status"] == "connected"
    assert set(live["state"]) == _LISTENER_STATE_KEYS


def test_ws_captions_sends_current_state_on_connect():
    """A listener who connects to an already live booth gets its status immediately."""
    booth = "golive-1-de"
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        _ws_join(ws, "Eve", "interpreter", "German", f"{booth}-audio")
        ws.send_text(json.dumps({"type": "booth:update-state", "mic_active": True, "ingest_connected": True}))
        ws.receive_text()

        with client.websocket_connect(f"/ws/captions/{booth}", cookies=_ws_auth()) as listener:
            msg = json.loads(listener.receive_text())

    assert msg["type"] == "booth:state"
    assert msg["state"]["ingest_status"] == "connected"
    assert set(msg["state"]) == _LISTENER_STATE_KEYS


def test_ws_listener_state_excludes_booth_internals():
    """Listeners only get live/lock changes, never booth chat or participants."""
    booth = "golive-1-es"
    with client.websocket_connect(f"/ws/captions/{booth}", cookies=_ws_auth()) as listener:
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
            _ws_join(ws, "Coord", "room_coordinator", "Spanish", f"{booth}-audio")
            listener.receive_text()  # status after join

            # Chat changes only interpreter-side state, so listeners get nothing.
            ws.send_text(json.dumps({"type": "booth:chat", "body": "booth-only note"}))
            ws.receive_text()  # booth:chat
            ws.receive_text()  # booth:state

            ws.send_text(json.dumps({"type": "booth:set-broadcast-unlocked", "unlocked": True}))
            ws.receive_text()
            raw = listener.receive_text()

    msg = json.loads(raw)
    assert msg["type"] == "booth:state"
    assert msg["state"]["broadcast_unlocked"] is True
    assert set(msg["state"]) == _LISTENER_STATE_KEYS
    assert "booth-only note" not in raw


class _RecordingWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


@pytest.mark.anyio
async def test_listener_status_uses_newest_booth_state():
    """A broadcast that finishes late must not hand listeners an older status."""
    from portal.globals import booths
    from portal.websockets.manager import broadcast_booth_state, listener_manager

    booth = "golive-1-it"
    _participant, stale = await booths.join_participant(
        booth_id=booth, display_name="Eve", role="interpreter", language="Italian", channel_id=f"{booth}-audio"
    )
    await booths.set_broadcast_unlocked(booth, True, "Italian", f"{booth}-audio")

    ws = _RecordingWebSocket()
    listener_manager.add(ws, booth)
    try:
        assert stale["broadcast_unlocked"] is False
        await broadcast_booth_state(booth, stale)
    finally:
        listener_manager.remove(ws, booth)

    assert json.loads(ws.sent[-1])["state"]["broadcast_unlocked"] is True


def test_ws_captions_unknown_booth_leaves_no_state_lock():
    """Connections to arbitrary booth IDs must not leave per-booth locks behind."""
    from portal.websockets.manager import listener_manager

    for i in range(3):
        with client.websocket_connect(f"/ws/captions/no-such-booth-{i}", cookies=_ws_auth()):
            pass

    assert not any(key.startswith("no-such-booth-") for key in listener_manager._state_locks)


class _BlockingWebSocket(_RecordingWebSocket):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def send_text(self, text: str) -> None:
        self.entered.set()
        await self.release.wait()
        await super().send_text(text)


@pytest.mark.anyio
async def test_listener_state_lock_serializes_then_cleans_up():
    """Overlapping status sends for one booth share a lock, which is dropped once idle."""
    from portal.globals import booths
    from portal.websockets.manager import listener_manager

    booth = "golive-1-nl"
    _participant, state = await booths.join_participant(
        booth_id=booth, display_name="Eve", role="interpreter", language="Dutch", channel_id=f"{booth}-audio"
    )
    first = _BlockingWebSocket()
    other = _RecordingWebSocket()
    listener_manager.add(other, booth)
    try:
        initial = asyncio.create_task(listener_manager.send_booth_state(first, booth))
        await first.entered.wait()
        broadcast = asyncio.create_task(listener_manager.broadcast_booth_state(booth, state))
        await asyncio.sleep(0)

        assert listener_manager._state_locks[booth].users == 2
        assert other.sent == []

        first.release.set()
        await asyncio.gather(initial, broadcast)
    finally:
        listener_manager.remove(other, booth)

    assert len(other.sent) == 1
    assert booth not in listener_manager._state_locks


def test_ws_initiate_handoff_active_interpreter_sets_offered_state():
    """Active interpreter initiating handoff sets handoff_state='offered'."""
    booth = _ws_booth("handoffoffered")
    channel = f"{booth}-audio"

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
        ws_b.receive_text()  # drain broadcast from A joining on ws_b

        _pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

        ws_a.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        msg = json.loads(ws_a.receive_text())
        ws_b.receive_text()  # same booth:state broadcast on ws_b

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_a
    assert msg["state"]["handoff_state"] == "offered"
    assert msg["state"]["handoff_initiator_id"] == pid_a


def test_ws_initiate_handoff_passive_interpreter_sets_requested_state():
    """Passive interpreter initiating handoff sets handoff_state='requested'."""
    booth = _ws_booth("handoffrequested")
    channel = f"{booth}-audio"

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
        ws_b.receive_text()  # drain broadcast from A joining on ws_b

        pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

        ws_b.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        msg = json.loads(ws_b.receive_text())
        ws_a.receive_text()  # same booth:state broadcast on ws_a

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_a
    assert msg["state"]["handoff_state"] == "requested"
    assert msg["state"]["handoff_initiator_id"] == pid_b


def test_ws_initiate_handoff_before_join_returns_error():
    """Sending initiate-handoff before joining returns booth:error."""
    with client.websocket_connect("/ws/booth/no-join-handoff", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"
    assert "Join the booth first" in msg["message"]


def test_ws_accept_handoff_from_offered_switches_active_interpreter():
    """Active offers handoff; passive accepts; passive becomes active."""
    booth = _ws_booth("handoffacceptoffered")
    channel = f"{booth}-audio"

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
        ws_b.receive_text()  # drain broadcast from A joining on ws_b

        pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

        # Active interpreter initiates -> offered
        ws_a.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        _msg_a = json.loads(ws_a.receive_text())
        _msg_b = json.loads(ws_b.receive_text())

        # Passive accepts -> becomes active
        ws_b.send_text(json.dumps({"type": "booth:accept-handoff"}))
        msg = json.loads(ws_b.receive_text())
        ws_a.receive_text()  # broadcast on ws_a

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_b
    assert msg["state"]["handoff_state"] == "idle"
    assert msg["state"]["handoff_initiator_id"] is None


def test_ws_accept_handoff_from_requested_switches_active_to_requester():
    """Passive requests handoff; active accepts/yields; requester becomes active."""
    booth = _ws_booth("handoffacceptrequested")
    channel = f"{booth}-audio"

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
        ws_b.receive_text()  # drain broadcast from A joining on ws_b

        pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

        # Passive interpreter initiates -> requested
        ws_b.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        _msg_b = json.loads(ws_b.receive_text())
        _msg_a = json.loads(ws_a.receive_text())

        # Active interpreter accepts/yields -> requester becomes active
        ws_a.send_text(json.dumps({"type": "booth:accept-handoff"}))
        msg = json.loads(ws_a.receive_text())
        ws_b.receive_text()  # broadcast on ws_b

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_b
    assert msg["state"]["handoff_state"] == "idle"
    assert msg["state"]["handoff_initiator_id"] is None


def test_ws_cancel_handoff_initiator_resets_state_to_idle():
    """Initiator can cancel an in-progress handoff; booth returns to idle."""
    booth = _ws_booth("handoffcancel")
    channel = f"{booth}-audio"

    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
        ws_b.receive_text()  # drain broadcast from A joining on ws_b

        _pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
        ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

        # Active interpreter initiates -> offered
        ws_a.send_text(json.dumps({"type": "booth:initiate-handoff"}))
        _msg_a = json.loads(ws_a.receive_text())
        _msg_b = json.loads(ws_b.receive_text())

        # Initiator cancels
        ws_a.send_text(json.dumps({"type": "booth:cancel-handoff"}))
        msg = json.loads(ws_a.receive_text())
        ws_b.receive_text()  # broadcast on ws_b

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_a
    assert msg["state"]["handoff_state"] == "idle"
    assert msg["state"]["handoff_initiator_id"] is None


def test_ws_live_interpreter_disconnect_clears_ingest_status():
    """When the live interpreter's socket drops, the booth is no longer reported as live."""
    booth = _ws_booth("ingestdrop")
    channel = f"{booth}-audio"

    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b:
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a:
            _ws_ready(ws_b, ws_a)
            pid_a, _ = _ws_join(ws_a, "IntA", "interpreter", "French", channel)
            ws_b.receive_text()  # drain broadcast from A joining on ws_b

            pid_b, _ = _ws_join(ws_b, "IntB", "interpreter", "French", channel)
            ws_a.receive_text()  # drain broadcast to ws_a when ws_b joins

            ws_a.send_text(json.dumps({"type": "booth:update-state", "mic_active": True, "ingest_connected": True}))
            live = json.loads(ws_a.receive_text())
            ws_b.receive_text()  # same booth:state broadcast on ws_b
            assert live["state"]["active_interpreter_id"] == pid_a
            assert live["state"]["ingest_status"] == "connected"

        # A's socket closed without booth:leave; B gets the state from the disconnect cleanup.
        msg = json.loads(ws_b.receive_text())

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_b
    assert msg["state"]["ingest_status"] == "disconnected"


# ── Layer 2: WHIP URL gated endpoint tests ────────────────────────────────────


def test_whip_url_active_interpreter_gets_url():
    """Active interpreter receives a WHIP URL from the gated endpoint."""
    client.post("/api/events/whip-gate/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    booth = "whip-gate-1-en"
    channel = "whip-gate/1/en"
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Active",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": channel,
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state

        res = client.get(
            "/api/events/whip-gate/booths/en/whip-url",
            params={"participant_id": pid},
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert "whip_url" in body
    assert body["channel_id"] == channel
    assert body["booth_id"] == booth
    assert body["whip_url"].endswith(f"/{channel}/whip")


def test_whip_url_standby_interpreter_rejected():
    """Standby interpreter receives 403 from the WHIP URL endpoint."""
    client.post("/api/events/whip-standby/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    booth = "whip-standby-1-en"
    channel = "whip-standby/1/en"

    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a:
        ws_a.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "IntA",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": channel,
                }
            )
        )
        joined_a = json.loads(ws_a.receive_text())
        if joined_a["type"] != "booth:joined":
            joined_a = json.loads(ws_a.receive_text())
        ws_a.receive_text()  # drain booth:state for IntA

        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b:
            ws_b.send_text(
                json.dumps(
                    {
                        "type": "booth:join",
                        "display_name": "IntB",
                        "role": "interpreter",
                        "language": "English",
                        "channel_id": channel,
                    }
                )
            )
            joined_b = json.loads(ws_b.receive_text())
            if joined_b["type"] != "booth:joined":
                joined_b = json.loads(ws_b.receive_text())
            pid_b = joined_b["participant_id"]
            ws_b.receive_text()  # drain booth:state for IntB

            ws_a.receive_text()  # drain IntB's join broadcast on ws_a

            res = client.get(
                "/api/events/whip-standby/booths/en/whip-url",
                params={"participant_id": pid_b},
                cookies=_ws_auth(),
            )

            # Cleanly leave to prevent broadcast deadlock during context manager exit
            ws_b.send_text(json.dumps({"type": "booth:leave"}))
            ws_b.receive_text()  # ws_b receives its own leave broadcast
            ws_a.receive_text()  # ws_a receives ws_b's leave broadcast

        ws_a.send_text(json.dumps({"type": "booth:leave"}))
        ws_a.receive_text()  # ws_a receives its own leave broadcast

    assert res.status_code == 403
    assert "active interpreter" in res.json()["detail"].lower()


def test_whip_url_active_coordinator_passes():
    """Active coordinator role receives 200 from the WHIP URL endpoint."""
    client.post("/api/events/whip-coord/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    booth = "whip-coord-1-en"
    channel = "whip-coord/1/en"
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Coord",
                    "role": "room_coordinator",
                    "language": "English",
                    "channel_id": channel,
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state

        res = client.get(
            "/api/events/whip-coord/booths/en/whip-url",
            params={"participant_id": pid},
        )

    assert res.status_code == 200, res.text
    body = res.json()
    assert "whip_url" in body
    assert body["whip_url"].endswith(f"/{channel}/whip")


def test_whip_url_unknown_participant_returns_404():
    """Unknown participant_id returns 404."""
    _ws_booth("whip-404", "en", "English")
    res = client.get(
        "/api/events/whip-404/booths/en/whip-url",
        params={"participant_id": "nonexistent"},
    )
    assert res.status_code == 404, res.text


def test_whip_url_missing_participant_id_returns_422():
    """Missing required participant_id query param returns 422."""
    client.post("/api/events/whip-missing/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    res = client.get("/api/events/whip-missing/booths/en/whip-url")
    assert res.status_code == 422


# ── Booth bootstrap flow tests (Issue #61) ────────────────────────────────────


def test_create_event_booth():
    """POST /api/events/{slug}/booths creates a booth and returns WHIP/WHEP URLs."""
    res = client.post(
        "/api/events/pycon2026/booths",
        json={
            "language_code": "en",
            "room_id": 1,
            "language": "English",
        },
    )
    assert res.status_code == 201
    body = res.json()
    assert body["booth_id"] == "pycon2026-1-en"
    assert body["event_slug"] == "pycon2026"
    assert body["language_code"] == "en"
    assert body["mediamtx_path"] == "pycon2026/1/en"
    assert body["room_id"] == 1
    assert body["whip_url"].endswith("/pycon2026/1/en/whip")
    assert body["whep_url"].endswith("/pycon2026/1/en/whep")


def test_create_event_booth_duplicate_returns_existing():
    """Creating the same booth twice returns the existing booth data."""
    client.post("/api/events/duptest/booths", json={"language_code": "fr", "language": "French"})
    res = client.post("/api/events/duptest/booths", json={"language_code": "fr", "language": "French"})
    assert res.status_code == 201
    assert res.json()["booth_id"] == "duptest-1-fr"


@pytest.mark.parametrize(
    ("case", "room_fields", "expected_name"),
    [
        ("omitted", {}, "Main Plenary Hall"),
        ("null", {"room_name": None}, "Main Plenary Hall"),
        ("empty", {"room_name": ""}, "Main Plenary Hall"),
        ("rename", {"room_name": "Renamed Hall"}, "Renamed Hall"),
    ],
)
def test_create_event_booth_preserves_existing_room_name(case, room_fields, expected_name):
    """An optional room name must not overwrite a saved name when omitted or empty."""
    url = f"/api/events/room-name-{case}/booths"
    first = client.post(url, json={"language_code": "en", "room_name": "Main Plenary Hall"})
    assert first.status_code == 201, first.text
    room_id = first.json()["room_id"]

    second = client.post(url, json={"language_code": "fr", "room_id": room_id, **room_fields})
    assert second.status_code == 201, second.text
    assert second.json()["room_id"] == room_id
    assert second.json()["language_code"] == "fr"

    async def saved_name():
        async with get_session() as session:
            room = await session.get(Room, room_id)
            assert room is not None
            return room.display_name

    assert anyio.run(saved_name) == expected_name


@pytest.mark.parametrize(
    ("case", "room_fields", "expected_name"),
    [("implicit", {}, "Main Room"), ("explicit", {"room_id": 99}, "Room 99")],
)
def test_create_event_booth_keeps_new_room_default_name(case, room_fields, expected_name):
    """New rooms still receive their usual fallback names."""
    response = client.post(f"/api/events/new-room-{case}/booths", json={"language_code": "en", **room_fields})
    assert response.status_code == 201, response.text
    room_id = response.json()["room_id"]

    async def saved_name():
        async with get_session() as session:
            room = await session.get(Room, room_id)
            assert room is not None
            return room.display_name

    assert anyio.run(saved_name) == expected_name


def test_create_event_booth_gives_each_room_it_adds_a_meeting_of_its_own():
    """A room this endpoint adds is saved with its own meeting link (#1485)."""
    import anyio
    from sqlalchemy import select

    from portal.database import get_session
    from portal.models import Room
    from portal.room_setup import default_jitsi_url

    # The first call adds the event's only room; the second names a room id that does not exist, which adds another.
    first = client.post("/api/events/meetings/booths", json={"language_code": "fr", "room_name": "主会场"})
    second = client.post(
        "/api/events/meetings/booths", json={"language_code": "fr", "room_id": 99, "room_name": "会议室"}
    )
    assert (first.status_code, second.status_code) == (201, 201)

    async def saved_rooms():
        async with get_session() as session:
            rooms = (await session.scalars(select(Room).order_by(Room.id))).all()
            return [(room.id, room.display_name, room.jitsi_url) for room in rooms]

    rooms = anyio.run(saved_rooms)
    assert [name for _, name, _ in rooms] == ["主会场", "会议室"]
    assert [link for _, _, link in rooms] == [
        default_jitsi_url("meetings", room_id, name) for room_id, name, _ in rooms
    ]


def test_create_event_booth_invalid_language_code():
    """Invalid language code returns 400."""
    res = client.post(
        "/api/events/pycon2026/booths",
        json={
            "language_code": "xyz",
            "language": "Unknown",
        },
    )
    assert res.status_code == 400


def test_create_event_booth_invalid_event_slug():
    """Invalid event slug returns 400."""
    res = client.post(
        "/api/events/--bad--/booths",
        json={
            "language_code": "en",
            "room_id": 1,
            "language": "English",
        },
    )
    assert res.status_code == 400


def test_list_event_booths():
    """GET /api/events/{slug}/booths lists booths for the event."""
    client.post("/api/events/listtest/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    client.post("/api/events/listtest/booths", json={"language_code": "de", "language": "German"})
    client.post("/api/events/other/booths", json={"language_code": "ja", "language": "Japanese"})

    res = client.get("/api/events/listtest/booths")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["event_slug"] == "listtest"
    assert len(body["booths"]) == 2
    codes = {b["language_code"] for b in body["booths"]}
    assert codes == {"en", "de"}
    # Each booth should have WHEP/WHIP URLs
    for b in body["booths"]:
        assert "whip_url" in b
        assert "whep_url" in b


def test_list_event_booths_empty():
    """Listing booths for a non-existent event returns empty list."""
    res = client.get("/api/events/nonexistent/booths")
    assert res.status_code == 200, res.text
    assert res.json()["booths"] == []


def test_interpreter_booth_by_identity_requires_auth():
    """Unauthenticated /interpreter/{slug}/{lang} redirects to login."""
    res = client.get("/interpreter/myevent/1/en", follow_redirects=False)
    assert res.status_code == 303
    assert "/login" in res.headers["location"]


def test_interpreter_booth_by_identity_page():
    """GET /interpreter/{event_slug}/{language_code} renders the booth page."""
    res = client.get("/interpreter/myevent/1/en", cookies=_interpreter_cookie("myevent", "en"))
    assert res.status_code == 200, res.text
    assert b"myevent-1-en" in res.content
    assert b"data-event-slug='myevent'" in res.content
    assert b"data-language-code='en'" in res.content
    assert b"data-whip-url=" in res.content
    assert b"data-whep-url=" in res.content


def test_interpreter_booth_by_identity_whip_whep_urls():
    """The identity-based booth page has correct WHIP and WHEP URLs."""
    res = client.get("/interpreter/fossasia/1/fr", cookies=_interpreter_cookie("fossasia", "fr"))
    assert res.status_code == 200, res.text
    content = res.content.decode()
    assert "fossasia/1/fr/whip" in content
    assert "fossasia/1/fr/whep" in content


def test_interpreter_booth_players_are_marked_as_staff_monitoring():
    """Listening usage leaves out interpreters hearing their booth or the floor (#1166)."""
    from portal.config import settings

    res = client.get("/interpreter/fossasia/1/fr", cookies=_interpreter_cookie("fossasia", "fr"))
    assert res.status_code == 200, res.text
    content = res.content.decode()
    assert f"data-whep-url='{settings.mediamtx_whip_base}/fossasia/1/fr/whep?monitor=1'" in content
    assert f"data-url='{settings.mediamtx_whip_base}/fossasia/1/floor/whep?monitor=1'" in content
    assert "/whep'" not in content, "an unmarked player URL"


def test_interpreter_booth_by_identity_no_role_returns_403():
    """Registered user without event membership gets 403 on the booth page."""
    # user_token without is_admin and no EventMembership in DB
    tok = create_user_token(user_id=999, email="norole@test.com", is_admin=False)
    res = client.get("/interpreter/norole-event/1/en", cookies={"user_token": tok})
    assert res.status_code == 403


def test_interpreter_booth_admin_user_gets_admin_role():
    """A user with is_admin=True gets the Admin role without needing a membership."""
    res = client.get("/interpreter/myevent/1/en", cookies=_admin_user_cookie())
    assert res.status_code == 200, res.text
    assert b"data-granted-role='admin'" in res.content


def test_full_bootstrap_flow():
    """End-to-end: create booth → access page → join → go live (get WHIP URL)."""
    # 1. Organiser creates booth via API
    create_res = client.post(
        "/api/events/bootstrap/booths",
        json={
            "language_code": "es",
            "language": "Spanish",
            "room_id": 5,
        },
    )
    assert create_res.status_code == 201
    booth = create_res.json()
    booth_id = booth["booth_id"]
    assert booth_id == "bootstrap-1-es"

    # 2. Interpreter accesses booth page (with valid invite token)
    page_res = client.get("/interpreter/bootstrap/1/es", cookies=_interpreter_cookie("bootstrap", "es"))
    assert page_res.status_code == 200
    assert b"bootstrap-1-es" in page_res.content

    # 3. Interpreter joins via WebSocket
    channel = booth["mediamtx_path"]
    with client.websocket_connect(f"/ws/booth/{booth_id}", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Interpreter A",
                    "role": "interpreter",
                    "language": "Spanish",
                    "channel_id": channel,
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state

        # 4. Active interpreter requests WHIP URL (Go Live)
        whip_res = client.get(
            "/api/events/bootstrap/booths/es/whip-url",
            params={"participant_id": pid},
        )
        assert whip_res.status_code == 200
        whip_body = whip_res.json()
        assert whip_body["whip_url"].endswith(f"/{channel}/whip")

        # 5. Verify WHEP URL is derivable from the same path
        whep_url = whip_body["whip_url"].replace("/whip", "/whep")
        assert f"/{channel}/whep" in whep_url


# ── Multi-event namespace isolation tests (#62) ──────────────────────────────


def test_event_booth_state_returns_existing():
    """Event-scoped state endpoint returns 200 for an existing booth."""
    client.post("/api/events/statetest/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    res = client.get("/api/events/statetest/booths/en/state")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["booth_id"] == "statetest-1-en"
    assert body["event_slug"] == "statetest"
    assert body["language_code"] == "en"


def test_event_booth_state_404_for_missing():
    """Event-scoped state returns 404 when booth does not exist."""
    res = client.get("/api/events/nosuchevent/booths/en/state")
    assert res.status_code == 404, res.text
    assert "No booth" in res.json()["detail"]


def test_event_booth_state_404_wrong_language():
    """Event-scoped state returns 404 when language not registered."""
    _ws_booth("langtest", "fr", "French")
    res = client.get("/api/events/langtest/booths/de/state")
    assert res.status_code == 404, res.text


def test_event_booth_state_does_not_autocreate():
    """Event-scoped state must not auto-create a booth."""
    client.get("/api/events/autocreate/booths/en/state")
    res = client.get("/api/events/autocreate/booths")
    assert res.json()["booths"] == []


def test_event_booth_state_loads_booth_missing_from_memory():
    """A booth that is in the database but not in memory (e.g. after a restart) still loads."""
    import anyio

    from portal.globals import booths

    created = client.post("/api/events/restarted/booths", json={"language_code": "fr", "language": "French"}).json()
    room_id = created["room_id"]
    anyio.run(booths.remove_booth, "restarted", room_id, "fr")

    res = client.get(f"/api/events/restarted/booths/fr/state?room_id={room_id}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["booth_id"] == f"restarted-{room_id}-fr"
    assert body["language"] == "French"
    assert body["participants"] == []


def test_event_booth_state_does_not_load_booth_from_other_event():
    """The database fallback only finds booths of the event in the URL."""
    import anyio

    from portal.globals import booths

    created = client.post("/api/events/ownerevent/booths", json={"language_code": "fr", "language": "French"}).json()
    room_id = created["room_id"]
    anyio.run(booths.remove_booth, "ownerevent", room_id, "fr")

    res = client.get(f"/api/events/otherevent/booths/fr/state?room_id={room_id}")
    assert res.status_code == 404
    assert anyio.run(booths.get_booth_for_event, "otherevent", room_id, "fr") is None


def test_event_booth_state_does_not_load_booth_of_deleted_event():
    """A booth of a deleted event is not loaded back from the database."""
    from datetime import datetime, timezone

    import anyio
    from sqlalchemy import update

    from portal.database import get_session
    from portal.globals import booths
    from portal.models import Event

    created = client.post("/api/events/deletedevent/booths", json={"language_code": "fr", "language": "French"}).json()
    room_id = created["room_id"]
    anyio.run(booths.remove_booth, "deletedevent", room_id, "fr")

    async def mark_deleted() -> None:
        async with get_session() as session:
            await session.execute(
                update(Event).where(Event.slug == "deletedevent").values(deleted_at=datetime.now(timezone.utc))
            )

    anyio.run(mark_deleted)

    res = client.get(f"/api/events/deletedevent/booths/fr/state?room_id={room_id}")
    assert res.status_code == 404


def test_event_booth_state_does_not_load_booth_whose_room_belongs_to_another_event():
    """A booth row pointing at another event's room is not loaded."""
    import anyio

    from portal.database import create_booth, create_event, create_room, get_session

    async def seed() -> int:
        from portal.models import DBBooth

        async with get_session() as session:
            owner = await create_event(session, slug="roomowner", display_name="Room Owner")
            borrower = await create_event(session, slug="roomborrower", display_name="Room Borrower")
            room = await create_room(session, event_id=owner.id, display_name="Main")

            session.add(
                DBBooth(
                    event_id=borrower.id,
                    room_id=room.id,
                    language_code="fr",
                    language_name="French",
                )
            )
            await session.flush()
            return room.id

    room_id = anyio.run(seed)

    res = client.get(f"/api/events/roomborrower/booths/fr/state?room_id={room_id}")
    assert res.status_code == 404


def test_event_booth_state_loads_booth_missing_from_memory_with_uppercase_url():
    """The database fallback normalises the event slug and language code like the in-memory lookup."""
    import anyio

    from portal.globals import booths

    created = client.post("/api/events/casecheck/booths", json={"language_code": "fr", "language": "French"}).json()
    room_id = created["room_id"]
    anyio.run(booths.remove_booth, "casecheck", room_id, "fr")

    res = client.get(f"/api/events/CaseCheck/booths/FR/state?room_id={room_id}")
    assert res.status_code == 200, res.text
    assert res.json()["booth_id"] == f"casecheck-{room_id}-fr"


def test_event_booth_whip_url_active_interpreter():
    """Event-scoped WHIP URL returns URL for active interpreter."""
    client.post("/api/events/whipevent/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    with client.websocket_connect("/ws/booth/whipevent-1-en", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Interp",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "whipevent/en",
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        pid = joined["participant_id"]
        ws.receive_text()  # drain booth:state

        res = client.get(
            "/api/events/whipevent/booths/en/whip-url",
            params={"participant_id": pid},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["whip_url"].endswith("/whipevent/1/en/whip")
        assert body["booth_id"] == "whipevent-1-en"


def test_event_booth_whip_url_standby_rejected():
    """Event-scoped WHIP URL rejects standby interpreter."""
    client.post("/api/events/whiprej/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    with client.websocket_connect("/ws/booth/whiprej-1-en", cookies=_ws_auth()) as ws:
        # First interpreter joins (becomes active)
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Active",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "whiprej/en",
                }
            )
        )
        ws.receive_text()  # joined
        ws.receive_text()  # state

        # Second interpreter joins (becomes standby)
        with client.websocket_connect("/ws/booth/whiprej-1-en", cookies=_ws_auth()) as ws2:
            ws2.send_text(
                json.dumps(
                    {
                        "type": "booth:join",
                        "display_name": "Standby",
                        "role": "interpreter",
                        "language": "English",
                        "channel_id": "whiprej/en",
                    }
                )
            )
            joined2 = json.loads(ws2.receive_text())
            if joined2["type"] != "booth:joined":
                joined2 = json.loads(ws2.receive_text())
            pid2 = joined2["participant_id"]
            ws2.receive_text()  # state

            res = client.get(
                "/api/events/whiprej/booths/en/whip-url",
                params={"participant_id": pid2},
            )
            assert res.status_code == 403


def test_cross_event_listing_isolation():
    """Booths created under event A must not appear in event B listing."""
    client.post("/api/events/isolatea/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    client.post("/api/events/isolatea/booths", json={"language_code": "fr", "language": "French"})
    client.post("/api/events/isolateb/booths", json={"language_code": "de", "language": "German"})

    a_res = client.get("/api/events/isolatea/booths")
    b_res = client.get("/api/events/isolateb/booths")

    assert len(a_res.json()["booths"]) == 2
    assert len(b_res.json()["booths"]) == 1
    assert all(b["event_slug"] == "isolatea" for b in a_res.json()["booths"])
    assert all(b["event_slug"] == "isolateb" for b in b_res.json()["booths"])


def test_cross_event_state_isolation():
    """Event-scoped state endpoint must not leak booths across events."""
    _ws_booth("eventx", "en", "English")
    # eventx-en exists, but asking eventy for 'en' must return 404
    res = client.get("/api/events/eventy/booths/en/state")
    assert res.status_code == 404, res.text


def test_cross_event_mediamtx_path_isolation():
    """Two events with the same language must get separate MediaMTX paths."""
    r1 = client.post("/api/events/confa/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    r2 = client.post("/api/events/confb/booths", json={"language_code": "en", "room_id": 1, "language": "English"})

    assert r1.json()["mediamtx_path"] == "confa/1/en"
    assert r2.json()["mediamtx_path"] == "confb/2/en"
    assert r1.json()["booth_id"] != r2.json()["booth_id"]


def test_ws_cross_event_join_rejected():
    """WebSocket join with mismatched event_slug must be rejected."""
    client.post("/api/events/evtreal/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    with client.websocket_connect("/ws/booth/evtreal-en", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Attacker",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "evtreal/en",
                    "event_slug": "wrongevent",  # mismatch!
                }
            )
        )
        resp = json.loads(ws.receive_text())
        assert resp["type"] == "booth:error"
        assert "does not belong" in resp["message"]


def test_ws_cross_event_join_accepted_with_correct_slug():
    """WebSocket join with matching event_slug must succeed."""
    client.post("/api/events/evtok/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    with client.websocket_connect("/ws/booth/evtok-1-en", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Good Interpreter",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "evtok/1/en",
                    "event_slug": "evtok",  # correct
                }
            )
        )
        resp = json.loads(ws.receive_text())
        assert resp["type"] == "booth:joined"


def test_full_isolation_flow():
    """End-to-end: two separate events share no state."""
    # Create booths for two events with the same language
    client.post("/api/events/fest1/booths", json={"language_code": "en", "room_id": 1, "language": "English"})
    client.post("/api/events/fest2/booths", json={"language_code": "en", "room_id": 1, "language": "English"})

    # Join fest1 booth
    with client.websocket_connect("/ws/booth/fest1-1-en", cookies=_ws_auth()) as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "booth:join",
                    "display_name": "Alice",
                    "role": "interpreter",
                    "language": "English",
                    "channel_id": "fest1/1/en",
                }
            )
        )
        joined = json.loads(ws.receive_text())
        if joined["type"] != "booth:joined":
            joined = json.loads(ws.receive_text())
        ws.receive_text()  # state

        # fest1 has 1 participant; fest2 has 0
        state1 = client.get("/api/events/fest1/booths/en/state").json()
        state2 = client.get("/api/events/fest2/booths/en/state").json()
        assert len(state1["participants"]) == 1
        assert len(state2["participants"]) == 0

        # fest2 listing must not show fest1 booths
        listing2 = client.get("/api/events/fest2/booths").json()
        assert all(b["event_slug"] == "fest2" for b in listing2["booths"])


# --- Secret guard tests ---


def test_weak_secret_raises_in_production():
    from portal.config import Settings

    s = Settings(debug=False, secret_key="change-me", jwt_secret="")
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        s.validate_production_secrets()


def test_weak_secret_allowed_in_debug_mode():
    from portal.config import Settings

    s = Settings(debug=True, secret_key="change-me", jwt_secret="")
    s.validate_production_secrets()  # must not raise


def test_strong_secret_passes_production():
    from portal.config import Settings

    s = Settings(
        debug=False,
        secret_key="a-strong-random-secret-0123456789abcdef",
        jwt_secret="",
        mediamtx_auth_hook_secret="media-hook-secret",
        booth_access_token="booth-access-secret-0123456789abcdef",
    )
    s.validate_production_secrets()  # must not raise


def test_missing_media_auth_hook_secret_raises_in_production():
    """Verify that production rejects missing MEDIAMTX_AUTH_HOOK_SECRET."""
    from portal.config import Settings

    s = Settings(
        debug=False,
        secret_key="a-strong-random-secret-0123456789abcdef",
        jwt_secret="",
        mediamtx_auth_hook_secret="",
    )
    with pytest.raises(RuntimeError, match="MEDIAMTX_AUTH_HOOK_SECRET"):
        s.validate_production_secrets()


def test_common_password_secret_raises_in_production():
    """Verify that common passwords in the weak defaults list are rejected in production."""
    from portal.config import Settings

    s = Settings(debug=False, secret_key="admin", jwt_secret="")
    with pytest.raises(RuntimeError, match="known-weak default value"):
        s.validate_production_secrets()


def test_none_secret_raises_in_production():
    """Verify that a None effective secret raises RuntimeError instead of TypeError."""
    from portal.config import Settings

    class NoneSecretSettings(Settings):
        @property
        def effective_jwt_secret(self) -> str:
            return None  # type: ignore[return-value]

    s = NoneSecretSettings(debug=False)
    with pytest.raises(RuntimeError, match="known-weak default value"):
        s.validate_production_secrets()


def test_short_secret_raises_in_production():
    """Verify that production rejects secrets shorter than 32 characters."""
    from portal.config import Settings

    s = Settings(
        debug=False,
        secret_key="short-key-not-in-weak-defaults",
        jwt_secret="",
        mediamtx_auth_hook_secret="media-hook-secret",
    )
    with pytest.raises(RuntimeError, match="too short"):
        s.validate_production_secrets()


def test_low_diversity_secret_raises_in_production():
    """Verify that secrets with low character diversity (e.g. repeated characters) are rejected."""
    from portal.config import Settings

    s = Settings(
        debug=False,
        secret_key="a" * 32,
        jwt_secret="",
        mediamtx_auth_hook_secret="media-hook-secret",
    )
    with pytest.raises(RuntimeError, match="character diversity"):
        s.validate_production_secrets()


def test_short_secret_allowed_in_debug_mode():
    """Verify that short secrets remain permitted when debug mode is enabled."""
    from portal.config import Settings

    s = Settings(debug=True, secret_key="tooshort", jwt_secret="")
    s.validate_production_secrets()  # must not raise


def test_exactly_32_char_secret_passes_production():
    """Verify that a compliant 32-character secret passes validation in production."""
    from portal.config import Settings

    s = Settings(
        debug=False,
        secret_key="0123456789abcdef0123456789abcdef",
        jwt_secret="",
        mediamtx_auth_hook_secret="media-hook-secret",
        booth_access_token="0123456789abcdef0123456789abcdef",
    )
    s.validate_production_secrets()  # must not raise


# ── Unified error pages (PR #263) ──────────────────────────────────────


def test_500_html_page_does_not_leak_exception_detail():
    """5xx HTML error pages must never render exc.detail — it can carry internal info."""
    from starlette.exceptions import HTTPException as StarletteHTTPException

    sentinel = "SECRET_DSN_postgres://user:pw@internal-host/db"

    async def _boom():
        raise StarletteHTTPException(status_code=500, detail=sentinel)

    app.add_api_route("/_test_boom_500", _boom)
    try:
        res = client.get("/_test_boom_500", headers={"accept": "text/html"})
    finally:
        # Remove the throwaway route so it cannot affect other tests.
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != "/_test_boom_500"]

    assert res.status_code == 500
    assert sentinel not in res.text
    assert "Something went wrong on our end" in res.text


def test_404_html_page_renders_unified_template():
    """Unknown paths render the unified error template with no Tailwind CDN."""
    res = client.get("/no-such-page-xyz-123", headers={"accept": "text/html"})

    assert res.status_code == 404, res.text
    assert "Page Not Found" in res.text
    assert "cdn.tailwindcss.com" not in res.text
    assert "/static/css/error.css" in res.text


# ── Embed route tests ──────────────────────────────────────────────────────────


def _embed_listener_token(event_slug: str = "test-event") -> str:
    """Helper: create a valid embed listener token for the given event slug."""
    from portal.auth import create_embed_token

    return create_embed_token(event_slug=event_slug)


def _seed_embed_event(event_slug: str = "test-event", language_code: str = "en") -> None:
    """Seed the DB with an event + booth via the public API (correct test pattern).

    Uses client.post() so the booth is recorded in SQLite, where the embed
    route's list_booths_for_event() will find it.
    """
    res = client.post(
        f"/api/events/{event_slug}/booths",
        json={"language_code": language_code, "language": language_code.upper()},
    )
    assert res.status_code in (200, 201), res.text


def test_embed_no_token_returns_403():
    """Missing ?token= must return 403, not 404 or 500."""
    # No accept header — get JSON error response for easy assertion.
    res = client.get("/embed/test-event/en")
    assert res.status_code == 403


def test_embed_invalid_token_returns_403():
    """A cryptographically invalid token must return 403."""
    res = client.get("/embed/test-event/en?token=this-is-not-a-jwt")
    assert res.status_code == 403


def test_embed_expired_token_returns_403():
    """An expired listener JWT must return 403 with 'expired' in the detail."""
    import time

    import jwt as _jwt

    from portal.config import settings

    now = int(time.time())
    payload = {
        "sub": "test",
        "role": "listener",
        "event_slug": "test-event",
        "iat": now - 7200,
        "exp": now - 3600,  # expired 1 hour ago
    }
    expired_token = _jwt.encode(payload, settings.effective_jwt_secret, algorithm="HS256")
    res = client.get(f"/embed/test-event/en?token={expired_token}")
    assert res.status_code == 403
    assert "expired" in res.json()["detail"].lower()


def test_embed_wrong_role_token_returns_403():
    """A valid JWT that is not a listener token (e.g. interpreter role) must return 403."""
    token = create_participant_token(
        booth_id=1,
        role="interpreter",
        event_slug="test-event",
        room_id=1,
        language_code="en",
    )
    res = client.get(f"/embed/test-event/en?token={token}")
    assert res.status_code == 403
    assert "listener" in res.json()["detail"].lower()


def test_embed_wrong_event_bola_returns_403():
    """A listener token for event-b must not access /embed/event-a/en (BOLA)."""
    token = _embed_listener_token(event_slug="event-b")
    res = client.get(f"/embed/event-a/en?token={token}")
    assert res.status_code == 403


def test_embed_valid_token_unknown_language_returns_404():
    """Auth passes but the language code has no booth — must return 404, not 403."""
    _seed_embed_event("test-event", "fr")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/zz?token={token}")  # 'zz' not seeded
    assert res.status_code == 404, res.text


def test_embed_valid_token_booth_offline_returns_200():
    """Auth passes and booth exists (even if not live) — must return 200 with HTML."""
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    assert "text/html" in res.headers["content-type"]


def test_embed_xss_tojson_escaping():
    """WHEP and caption URLs injected via tojson must not break out of the JS string.

    tojson wraps in JSON quotes and escapes </script>, so injection from
    channel_id values is blocked regardless of their content.
    """
    _seed_embed_event("xss-event", "en")

    token = _embed_listener_token(event_slug="xss-event")
    res = client.get(f"/embed/xss-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    # Confirm the response has the tojson-safe script block markers and no raw injection.
    assert "</script><script>" not in res.text


def test_embed_listener_token_purpose_enforcement():
    """Verify that a normal listener token (without purpose='embed') is rejected by the embed route."""
    from portal.auth import create_listener_token

    _seed_embed_event("test-event", "en")
    token = create_listener_token(event_slug="test-event")

    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 403
    assert "Token must be an embed token" in res.text


def test_embed_cache_control_no_store():
    """Every embed response must carry Cache-Control: no-store, private."""
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cc = res.headers.get("cache-control", "")
    assert "no-store" in cc
    assert "private" in cc


def test_embed_referrer_policy_header():
    """Every embed response must carry Referrer-Policy: no-referrer."""
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    assert res.headers.get("referrer-policy") == "no-referrer"


def test_embed_frame_ancestors_default(monkeypatch):
    """When EMBED_ALLOWED_ORIGINS is empty, CSP must be exactly 'frame-ancestors *'."""
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    assert res.headers.get("content-security-policy") == "frame-ancestors *"


def test_embed_frame_ancestors_restricted(monkeypatch):
    """When EMBED_ALLOWED_ORIGINS is set to one origin, CSP must reflect it exactly."""
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://partner.example.com")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    assert res.headers.get("content-security-policy") == "frame-ancestors https://partner.example.com"


def test_embed_frame_ancestors_multi_origin(monkeypatch):
    """Comma-separated EMBED_ALLOWED_ORIGINS must produce a space-separated CSP header.

    Asserts the exact header value — not just containment — to catch the
    bug of passing raw comma-separated input to frame-ancestors, which
    browsers silently ignore.
    """
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://a.com, https://b.com")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    assert res.headers.get("content-security-policy") == "frame-ancestors https://a.com https://b.com"


def test_embed_headless_mode_config():
    """When headless=true, the config payload should contain headless: true and the class should be added."""
    _seed_embed_event("test-event", "en")
    token = _embed_listener_token(event_slug="test-event")

    # Normal request
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200
    assert 'class="player headless"' not in res.text
    assert '"headless": false' in res.text

    # Headless request
    res = client.get(f"/embed/test-event/en?token={token}&headless=true", headers={"accept": "text/html"})
    assert res.status_code == 200
    assert 'class="player headless"' in res.text
    assert '"headless": true' in res.text


def test_embed_postmessage_target_origin_single(monkeypatch):
    """When one origin is configured, target_origin matches it exactly."""
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://partner.example.com")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert '"target_origin": "https://partner.example.com"' in res.text
    assert '"allowed_origins": ["https://partner.example.com"]' in res.text


def test_embed_postmessage_target_origin_multi(monkeypatch):
    """When multiple origins are configured, target_origin falls back to '*' for the browser API limitation, but allowed_origins contains the full list."""
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://a.com, https://b.com")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert '"target_origin": "*"' in res.text
    assert '"allowed_origins": ["https://a.com", "https://b.com"]' in res.text


def test_embed_postmessage_target_origin_empty(monkeypatch):
    """When no origins are configured, target_origin falls back to '*' and allowed_origins is empty."""
    from portal.config import settings

    monkeypatch.setattr(settings, "embed_allowed_origins", "")
    _seed_embed_event("test-event", "en")

    token = _embed_listener_token(event_slug="test-event")
    res = client.get(f"/embed/test-event/en?token={token}", headers={"accept": "text/html"})
    assert '"target_origin": "*"' in res.text
    assert '"allowed_origins": []' in res.text


def test_embed_captions_opt_in_websocket_auth():
    """The embed listener token must satisfy resolve_ws_auth for /ws/captions/{booth_id}.

    booth_id is always '{event_slug}-{language_code}', which starts with
    '{event_slug}-', satisfying the startswith check in resolve_ws_auth.
    This test verifies the token claim shape without making a live WS connection.
    """
    from portal.auth import decode_token

    token = _embed_listener_token(event_slug="test-event")
    payload = decode_token(token)

    # Verify the listener kind and event_slug claims match what resolve_ws_auth expects.
    # Listening is not a role (#757), so the token carries a kind instead.
    assert payload.get("kind") == "listener"
    assert payload.get("role") is None
    assert payload.get("event_slug") == "test-event"

    # Verify the booth_id produced by make_booth_id satisfies the startswith check.
    booth_id = "test-event-1-en"  # make_booth_id("test-event", 1, 1,  "en")
    assert booth_id.startswith(f"{payload['event_slug']}-")


def test_ws_captions_allows_anonymous():
    """Anonymous connection to captions websocket is permitted for public subtitle streaming."""
    with client.websocket_connect("/ws/captions/test-event-1-en"):
        # Connected successfully without 403 / 4001
        pass


def test_ws_captions_rejects_invalid_token():
    """Invalid token provided to captions websocket is rejected."""
    from fastapi.websockets import WebSocketDisconnect

    # The socket is accepted and then closed, so the browser receives 4001 (not 1006).
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/captions/test-event-1-en?token=invalid.jwt.token") as ws:
            ws.receive_text()
    assert exc_info.value.code == 4001


def test_ws_captions_token_rejects_prefix_sharing_different_event_slug():
    """Token for 'event-a' must be rejected with 4003 when connecting to 'event-a-other-1-en'."""
    from fastapi.websockets import WebSocketDisconnect

    token_event_a = _embed_listener_token(event_slug="event-a")

    # Connecting to a booth belonging to 'event-a-other' with token for 'event-a' must be rejected
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/captions/event-a-other-1-en?token={token_event_a}") as ws:
            ws.receive_text()
    assert exc_info.value.code == 4003

    # Connecting to 'event-a-1-en' with token for 'event-a' must succeed
    with client.websocket_connect(f"/ws/captions/event-a-1-en?token={token_event_a}"):
        pass


def test_ws_captions_allows_cross_origin_with_ambient_cookies():
    """Cross-origin connection from an external client with ambient cookies must not fail origin checks."""
    headers = {"origin": "https://external-client.example.org"}
    cookies = {"user_token": "some-ambient-cookie"}
    with client.websocket_connect("/ws/captions/test-event-1-en", headers=headers, cookies=cookies):
        pass


def test_ws_captions_enforces_anonymous_admission_limit(monkeypatch):
    """Anonymous connections are rejected with 1008 when the booth connection limit is reached.
    Token-bearing listeners do not consume anonymous admission slots."""
    from fastapi.websockets import WebSocketDisconnect

    from portal.config import settings

    monkeypatch.setattr(settings, "max_anonymous_caption_listeners_per_booth", 1)

    token = _embed_listener_token(event_slug="test-limit")
    # Token-bearing listener is active
    with client.websocket_connect(f"/ws/captions/test-limit-1-en?token={token}"):
        # First anonymous connection should still succeed
        with client.websocket_connect("/ws/captions/test-limit-1-en"):
            # Second anonymous connection exceeds limit of 1 and is rejected with 1008
            with pytest.raises(WebSocketDisconnect) as exc_info:
                # Accepted then closed, so the browser sees 1008 rather than an HTTP 403.
                with client.websocket_connect("/ws/captions/test-limit-1-en") as ws:
                    ws.receive_text()
            assert exc_info.value.code == 1008


def test_ws_captions_zero_anonymous_limit_does_not_populate_anon_rooms(monkeypatch):
    """When max_anonymous_caption_listeners_per_booth is 0, anonymous requests are rejected
    without creating an empty entry in listener_manager._anon_rooms."""
    from fastapi.websockets import WebSocketDisconnect

    from portal.config import settings
    from portal.websockets.manager import listener_manager

    monkeypatch.setattr(settings, "max_anonymous_caption_listeners_per_booth", 0)

    booth_id = "test-zero-anon-limit"
    assert booth_id not in listener_manager._anon_rooms

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/captions/{booth_id}") as ws:
            ws.receive_text()
    assert exc_info.value.code == 1008

    # Must NOT have created an empty set entry in _anon_rooms!
    assert booth_id not in listener_manager._anon_rooms


def test_ws_captions_releases_reservation_on_cancellation(monkeypatch):
    """If accept() raises an exception (or is cancelled), the reservation is released."""
    import asyncio

    from starlette.websockets import WebSocket

    from portal.websockets.manager import listener_manager

    booth_id = "test-cancel-reservation"

    async def mock_accept(self, subprotocol=None):
        raise asyncio.CancelledError()

    monkeypatch.setattr(WebSocket, "accept", mock_accept)

    try:
        with client.websocket_connect(f"/ws/captions/{booth_id}"):
            pass
    except BaseException:
        pass

    assert listener_manager.count_anonymous(booth_id) == 0


# ── TTS WebSocket Auth tests ──────────────────────────────────────────────────


def test_ws_tts_rejects_anonymous():
    """Anonymous connection to TTS websocket without auth is rejected."""
    with client.websocket_connect("/ws/tts/1/en/testcon-1-en") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
    assert exc_info.value.code == 4003

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws/tts/1/en/testcon-1-en") as ws:
            _expect_refusal(ws)


def test_ws_tts_auth_failure_closes_with_4003_not_1006():
    """Auth failure must accept the handshake before closing with code 4003.

    Verifies that ws_tts calls accept() before close() so that the connection
    is accepted and closed with application code 4003 rather than failing at
    the HTTP handshake level. Entering the websocket_connect context before
    asserting on _expect_refusal(ws) ensures that a pre-accept handshake
    rejection fails the test on context entry.
    """
    with client.websocket_connect("/ws/tts/1/en/testcon-1-en") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_accepts_listener_cookie():
    """Listener cookie is accepted if it matches the event."""
    import anyio

    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest", display_name="TTS", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    # Needs valid Origin if testing cookie fallback
    headers = {"Origin": "http://testserver"}

    with client.websocket_connect(
        f"/ws/tts/{room_id}/en/ttstest-{room_id}-en", cookies={"listener_code_ttstest": "secret123"}, headers=headers
    ):
        pass  # Connection accepted


def test_ws_tts_rejects_mismatched_origin_scheme():
    import anyio
    from fastapi.websockets import WebSocketDisconnect

    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-scheme", display_name="TTS Scheme", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    # Websocket URL is http://testserver/ws/tts/...
    # An Origin of https://testserver should be rejected because scheme does not match
    headers = {"Origin": "https://testserver"}

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest-scheme-{room_id}-en",
            cookies={"listener_code_ttstest-scheme": "secret123"},
            headers=headers,
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_rejects_mismatched_room():
    import anyio

    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest2", display_name="TTS 2", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    from fastapi.websockets import WebSocketDisconnect

    headers = {"Origin": "http://testserver"}

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id + 1}/en/ttstest2-{room_id}-en",
            cookies={"listener_code_ttstest2": "secret123"},
            headers=headers,
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest2-{room_id + 1}-en",
            cookies={"listener_code_ttstest2": "secret123"},
            headers=headers,
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_throttles_wrong_listener_cookies():
    """Cookie guesses on /ws/tts spend the same join-code budget as /ws/captions."""
    import anyio
    from fastapi.websockets import WebSocketDisconnect

    from portal import join_code_limit
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-throttle", display_name="TTS Throttle", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)
    url = f"/ws/tts/{room_id}/en/ttstest-throttle-{room_id}-en"
    headers = {"Origin": "http://testserver"}

    join_code_limit._join_code_attempts.clear()
    try:
        for i in range(join_code_limit.JOIN_CODE_RATE_LIMIT):
            with pytest.raises(WebSocketDisconnect) as exc_info:
                with client.websocket_connect(
                    url, cookies={"listener_code_ttstest-throttle": f"wrong{i}"}, headers=headers
                ) as ws:
                    _expect_refusal(ws)
            assert exc_info.value.code == 4003

        # The budget is spent, so even the right code is refused until the window ends,
        # with 1008 as on /ws/captions so the listener retries instead of giving up.
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                url, cookies={"listener_code_ttstest-throttle": "secret123"}, headers=headers
            ) as ws:
                _expect_refusal(ws)
        assert exc_info.value.code == 1008
    finally:
        join_code_limit._join_code_attempts.clear()


def test_ws_tts_listener_cookie_for_event_without_code_is_not_an_attempt():
    """An event with no join code has nothing to guess, so the cookie is refused without spending the budget."""
    import anyio
    from fastapi.websockets import WebSocketDisconnect

    from portal import join_code_limit
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-nocode", display_name="TTS No Code")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    join_code_limit._join_code_attempts.clear()
    try:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(
                f"/ws/tts/{room_id}/en/ttstest-nocode-{room_id}-en",
                cookies={"listener_code_ttstest-nocode": "anything"},
                headers={"Origin": "http://testserver"},
            ) as ws:
                _expect_refusal(ws)
        assert exc_info.value.code == 4003
        assert not join_code_limit._join_code_attempts
    finally:
        join_code_limit._join_code_attempts.clear()


def test_ws_tts_cleanup_on_disconnect():
    import anyio

    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest3", display_name="TTS 3", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    headers = {"Origin": "http://testserver"}

    # We can check the internal tts_manager state.
    from portal.websockets.manager import tts_manager

    key = tts_manager._get_key(room_id, "en", f"ttstest3-{room_id}-en")
    initial_count = len(tts_manager._rooms.get(key, set()))

    with client.websocket_connect(
        f"/ws/tts/{room_id}/en/ttstest3-{room_id}-en", cookies={"listener_code_ttstest3": "secret123"}, headers=headers
    ):
        assert len(tts_manager._rooms.get(key, set())) == initial_count + 1

    # After exit, the context manager closes the websocket
    import time

    time.sleep(0.1)  # allow time for cleanup
    assert len(tts_manager._rooms.get(key, set())) == initial_count


def test_ws_tts_rejects_unscoped_query_token():
    import anyio
    import jwt
    from fastapi.websockets import WebSocketDisconnect

    from portal.config import settings
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-unscoped", display_name="TTS Unscoped", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    unscoped_token = jwt.encode({"sub": "user1", "role": "viewer"}, settings.effective_jwt_secret, algorithm="HS256")

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest-unscoped-{room_id}-en?token={unscoped_token}"
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_accepts_and_rejects_scoped_tokens():
    import anyio
    from fastapi.websockets import WebSocketDisconnect

    from portal.auth import create_listener_token, create_participant_token
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-scoped", display_name="TTS Scoped", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    # Valid listener token
    listener_tok = create_listener_token(event_slug="ttstest-scoped")
    with client.websocket_connect(f"/ws/tts/{room_id}/en/ttstest-scoped-{room_id}-en?token={listener_tok}"):
        pass

    # Listener token with mismatched event
    bad_listener_tok = create_listener_token(event_slug="other-event")
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest-scoped-{room_id}-en?token={bad_listener_tok}"
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003

    # Valid participant token
    part_tok = create_participant_token(
        booth_id=1,
        role="interpreter",
        event_slug="ttstest-scoped",
        room_id=room_id,
        language_code="en",
    )
    with client.websocket_connect(f"/ws/tts/{room_id}/en/ttstest-scoped-{room_id}-en?token={part_tok}"):
        pass

    # Participant token with wrong language
    bad_part_tok = create_participant_token(
        booth_id=1,
        role="interpreter",
        event_slug="ttstest-scoped",
        room_id=room_id,
        language_code="fr",
    )
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/tts/{room_id}/en/ttstest-scoped-{room_id}-en?token={bad_part_tok}") as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_rejects_unpermitted_registered_user_cookie():
    """Registered user without membership or listener join code is rejected."""
    import anyio
    from fastapi.websockets import WebSocketDisconnect

    from portal.auth import create_user_token
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-unauth-user", display_name="TTS Unauth User", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    user_tok = create_user_token(user_id=8888, email="unauth@example.com", is_admin=False)
    headers = {"Origin": "http://testserver"}

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest-unauth-user-{room_id}-en",
            cookies={"user_token": user_tok},
            headers=headers,
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_accepts_permitted_registered_user_cookie():
    """Registered user with membership to the event/booth is accepted."""
    import anyio

    from portal.auth import create_user_token
    from portal.database import (
        create_booth,
        create_event,
        create_room,
        create_user,
        get_session,
    )
    from portal.models import EventMembership

    async def setup():
        async with get_session() as session:
            user = await create_user(session, email="owner@example.com", display_name="Owner")
            ev = await create_event(session, slug="ttstest-auth-user", display_name="TTS Auth User")
            room = await create_room(session, event_id=ev.id, display_name="Main Room")
            await create_booth(session, event_id=ev.id, room_id=room.id, language_code="en", language_name="English")
            session.add(EventMembership(user_id=user.id, event_id=ev.id, role="event_owner"))
            await session.flush()
            return user.id, room.id

    user_id, room_id = anyio.run(setup)

    user_tok = create_user_token(user_id=user_id, email="owner@example.com", is_admin=False)
    headers = {"Origin": "http://testserver"}

    with client.websocket_connect(
        f"/ws/tts/{room_id}/en/ttstest-auth-user-{room_id}-en",
        cookies={"user_token": user_tok},
        headers=headers,
    ):
        pass


def test_ws_tts_accepts_registered_user_with_listener_cookie():
    """Registered user without membership but with valid listener code is accepted."""
    import anyio

    from portal.auth import create_user_token
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-reg-listener", display_name="TTS Reg Listener", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    user_tok = create_user_token(user_id=9999, email="attendee@example.com", is_admin=False)
    headers = {"Origin": "http://testserver"}

    with client.websocket_connect(
        f"/ws/tts/{room_id}/en/ttstest-reg-listener-{room_id}-en",
        cookies={
            "user_token": user_tok,
            "listener_code_ttstest-reg-listener": "secret123",
        },
        headers=headers,
    ):
        pass


def test_ws_tts_rejects_unscoped_session_cookie():
    """Unscoped session_token cookie is rejected."""
    import anyio
    import jwt
    from fastapi.websockets import WebSocketDisconnect

    from portal.config import settings
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-unscoped-sess", display_name="TTS Unscoped Sess", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)

    unscoped_tok = jwt.encode({"sub": "user1", "role": "viewer"}, settings.effective_jwt_secret, algorithm="HS256")
    headers = {"Origin": "http://testserver"}

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(
            f"/ws/tts/{room_id}/en/ttstest-unscoped-sess-{room_id}-en",
            cookies={"session_token": unscoped_tok},
            headers=headers,
        ) as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_ws_tts_accepts_translated_target_language():
    """Translated TTS target may differ from source booth language.

    Regression for the translation pipeline key
    (room_id, target_lang, source_booth_id): a French listener on an
    English source booth subscribes to /ws/tts/{room}/fr/{slug}-{room}-en.
    Room and event scope must still match; only the language is allowed
    to differ.
    """
    import anyio

    from portal.auth import create_participant_token
    from portal.database import Event, Room, get_session

    async def setup():
        async with get_session() as session:
            ev = Event(slug="ttstest-translated", display_name="TTS Translated", listener_join_code="secret123")
            session.add(ev)
            await session.flush()
            room = Room(display_name="r", event_id=ev.id, audio_delay_ms=0)
            session.add(room)
            await session.flush()
            return room.id

    room_id = anyio.run(setup)
    headers = {"Origin": "http://testserver"}

    # Listener-cookie path with translated target.
    with client.websocket_connect(
        f"/ws/tts/{room_id}/fr/ttstest-translated-{room_id}-en",
        cookies={"listener_code_ttstest-translated": "secret123"},
        headers=headers,
    ):
        pass

    # Participant token scoped to the target language is accepted.
    fr_tok = create_participant_token(
        booth_id=1,
        role="interpreter",
        event_slug="ttstest-translated",
        room_id=room_id,
        language_code="fr",
    )
    with client.websocket_connect(f"/ws/tts/{room_id}/fr/ttstest-translated-{room_id}-en?token={fr_tok}"):
        pass


# ── Refactor coverage: missing event, context keys, allowlists, CSP policy ──


def test_embed_missing_event_returns_404():
    """A structurally valid embed token for a nonexistent event must 404 (not 500)."""
    token = _embed_listener_token(event_slug="ghost-event")
    res = client.get(f"/embed/ghost-event/en?token={token}")
    assert res.status_code == 404
    assert "event not found" in res.json()["detail"].lower()


def test_build_embed_context_keys_and_fallbacks():
    """_build_embed_context must expose the full key set with the documented fallbacks."""
    from portal.routers.listener import _build_embed_context

    ctx = _build_embed_context(
        event_slug="test-event",
        language_code="FR",
        whep_url="https://cdn.example/whep",
        caption_url="wss://example/ws/captions/b",
        token="tok",
        safe_theme="dark",
        safe_primary="3b82f6",
        safe_font="inter",
        captions=True,
        safe_custom_css=None,
        target_lang=None,
        headless=False,
        postmessage_target_origin="*",
        allowed_origins_list=[],
        audio_delay_ms=250,
    )

    assert set(ctx.keys()) == {
        "event_slug",
        "language_code",
        "whep_url",
        "caption_url",
        "tts_url",
        "audio_mode",
        "token",
        "theme",
        "primary_color",
        "font_family",
        "captions_enabled",
        "custom_css_url",
        "target_lang_code",
        "js_version",
        "headless",
        "postmessage_target_origin",
        "allowed_origins_list",
        "audio_delay_ms",
    }
    assert ctx["audio_mode"] == "whep"
    assert ctx["tts_url"] == ""
    # font is capitalised for display
    assert ctx["font_family"] == "Inter"
    # target_lang=None must fall back to the lower-cased language code
    assert ctx["target_lang_code"] == "fr"
    assert ctx["captions_enabled"] is True
    assert ctx["audio_delay_ms"] == 250
    assert ctx["custom_css_url"] is None

    # An explicit target_lang must win and be lower-cased
    ctx2 = _build_embed_context(
        event_slug="test-event",
        language_code="FR",
        whep_url="w",
        caption_url="c",
        token="t",
        safe_theme="dark",
        safe_primary="3b82f6",
        safe_font="roboto",
        captions=False,
        safe_custom_css="https://cdn.example/x.css",
        target_lang="ES",
        headless=True,
        postmessage_target_origin="*",
        allowed_origins_list=[],
        audio_delay_ms=0,
    )
    assert ctx2["target_lang_code"] == "es"
    assert ctx2["font_family"] == "Roboto"


def test_sanitize_embed_theme_allowlist():
    """Only allowlisted theme/font values pass; everything else falls back to defaults."""
    from portal.routers.listener import _DEFAULT_PRIMARY, _sanitize_embed_theme

    # Valid values pass through unchanged, https custom CSS is kept.
    assert _sanitize_embed_theme("light", "roboto", "abcdef", "https://cdn.example/x.css") == (
        "light",
        "roboto",
        "abcdef",
        "https://cdn.example/x.css",
    )

    # Invalid theme/font/color fall back; non-https custom CSS is dropped.
    theme, font, primary, css = _sanitize_embed_theme("neon", "comic-sans", "not-a-color", "http://insecure/x.css")
    assert theme == "light"
    assert font == "inter"
    assert primary == _DEFAULT_PRIMARY
    assert css is None

    # No custom CSS supplied stays None.
    assert _sanitize_embed_theme("dark", "inter", "3b82f6", None)[3] is None


def test_build_embed_frame_policy_variants(monkeypatch):
    """frame-ancestors CSP and postMessage target origin must follow embed_allowed_origins."""
    from portal.config import settings
    from portal.routers.listener import _build_embed_frame_policy

    monkeypatch.setattr(settings, "embed_allowed_origins", "")
    assert _build_embed_frame_policy() == ("frame-ancestors *", [], "*")

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://partner.example.com")
    assert _build_embed_frame_policy() == (
        "frame-ancestors https://partner.example.com",
        ["https://partner.example.com"],
        "https://partner.example.com",
    )

    monkeypatch.setattr(settings, "embed_allowed_origins", "https://a.com, https://b.com")
    assert _build_embed_frame_policy() == (
        "frame-ancestors https://a.com https://b.com",
        ["https://a.com", "https://b.com"],
        "*",
    )


def test_embed_rendered_html_uses_sanitized_theme_values():
    """Sanitized theming must still flow into the rendered template after the refactor."""
    _seed_embed_event("test-event", "en")
    token = _embed_listener_token(event_slug="test-event")

    res = client.get(
        f"/embed/test-event/en?token={token}&theme=neon&primaryColor=zzz&font=comic-sans",
        headers={"accept": "text/html"},
    )
    assert res.status_code == 200, res.text
    assert "text/html" in res.headers["content-type"]
    # Invalid primaryColor falls back to the default VoxBento blue in the CSS variable.
    assert "#2563eb" in res.text
    # The embed-config payload still carries the delay after the refactor.
    assert '"audio_delay_ms"' in res.text
    # CSP header is still emitted with the sanitized policy.
    assert "frame-ancestors" in res.headers.get("content-security-policy", "")


def _seed_ai_embed_room(
    event_slug: str = "ai-event",
    *,
    lang_code: str = "es",
    lang_name: str = "Spanish",
    floor_translation_enabled: bool = True,
    floor_tts_enabled: bool = True,
    lang_enabled: bool = True,
    lang_tts_enabled: bool = True,
    with_booth: bool = False,
) -> int:
    async def setup() -> int:
        async with get_session() as session:
            ev = await create_event(session, slug=event_slug, display_name="AI Event")
            room = await create_room(session, event_id=ev.id, display_name="Main Hall")
            room.floor_translation_enabled = floor_translation_enabled
            room.floor_tts_enabled = floor_tts_enabled
            session.add(
                RoomTranslationLanguage(
                    room_id=room.id,
                    language_code=lang_code,
                    language_name=lang_name,
                    enabled=lang_enabled,
                    tts_enabled=lang_tts_enabled,
                )
            )
            if with_booth:
                await create_booth(
                    session,
                    event_id=ev.id,
                    room_id=room.id,
                    language_code=lang_code,
                    language_name=lang_name,
                )
            await session.flush()
            return room.id

    return anyio.run(setup)


def _extract_embed_config(html: str) -> dict:
    match = re.search(r'<script type="application/json" id="embed-config">(.*?)</script>', html, re.S)
    assert match, "embed-config JSON block not found"
    return json.loads(match.group(1))


def test_embed_ai_voice_channel_resolves_tts_config():
    room_id = _seed_ai_embed_room("ai-voice-ev", lang_code="es", floor_tts_enabled=True, lang_tts_enabled=True)
    token = _embed_listener_token("ai-voice-ev")
    res = client.get(f"/embed/ai-voice-ev/{room_id}/es?token={token}&captions=true", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cfg = _extract_embed_config(res.text)
    assert cfg["audio_mode"] == "tts"
    assert cfg["whep_url"] == ""
    assert cfg["tts_url"].endswith(f"/ws/tts/{room_id}/es/ai-voice-ev-{room_id}-floor")
    assert cfg["caption_url"].endswith(f"/ws/captions/ai-voice-ev-{room_id}-es")
    assert cfg["target_lang_code"] == "es"
    assert cfg["captions_enabled"] is True


def test_embed_ai_text_channel_resolves_captions_only():
    room_id = _seed_ai_embed_room("ai-text-ev", lang_code="de", floor_tts_enabled=True, lang_tts_enabled=False)
    token = _embed_listener_token("ai-text-ev")
    res = client.get(f"/embed/ai-text-ev/{room_id}/de?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cfg = _extract_embed_config(res.text)
    assert cfg["audio_mode"] == "none"
    assert cfg["whep_url"] == ""
    assert cfg["tts_url"] == ""
    assert cfg["caption_url"].endswith(f"/ws/captions/ai-text-ev-{room_id}-de")
    assert cfg["captions_enabled"] is True


def test_embed_ai_text_caption_ws_delivers_caption():
    room_id = _seed_ai_embed_room("ai-cap-ev", lang_code="de", floor_tts_enabled=True, lang_tts_enabled=False)
    token = _embed_listener_token("ai-cap-ev")
    res = client.get(f"/embed/ai-cap-ev/{room_id}/de?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cfg = _extract_embed_config(res.text)

    channel = f"ai-cap-ev-{room_id}-de"
    payload = {"type": "translated_caption", "status": "final", "text": "Hallo Welt"}
    with client.websocket_connect(f"{cfg['caption_url']}?token={token}") as ws:
        ws.portal.call(listener_manager.broadcast, channel, payload)
        received = []

        def read_until_caption() -> None:
            for _ in range(5):
                msg = ws.receive_json()
                received.append(msg)
                if msg.get("type") == "translated_caption":
                    return

        reader = threading.Thread(target=read_until_caption, daemon=True)
        reader.start()
        reader.join(5.0)
        assert not reader.is_alive(), "Timed out waiting for caption message"
        assert any(m == payload for m in received), f"Expected caption payload, got {received}"


def test_embed_disabled_ai_language_returns_404():
    room_id = _seed_ai_embed_room("ai-off-ev", lang_code="fr", lang_enabled=False)
    token = _embed_listener_token("ai-off-ev")
    res = client.get(f"/embed/ai-off-ev/{room_id}/fr?token={token}")
    assert res.status_code == 404


def test_embed_booth_takes_precedence_over_ai_language():
    room_id = _seed_ai_embed_room("both-ev", lang_code="es", with_booth=True)
    token = _embed_listener_token("both-ev")
    res = client.get(f"/embed/both-ev/{room_id}/es?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cfg = _extract_embed_config(res.text)
    assert cfg["audio_mode"] == "whep"
    assert cfg["whep_url"].endswith(f"/both-ev/{room_id}/es/whep")
    assert cfg["tts_url"] == ""


def test_embed_legacy_single_room_route_supports_ai_voice():
    room_id = _seed_ai_embed_room("single-ai-ev", lang_code="es")
    token = _embed_listener_token("single-ai-ev")
    res = client.get(f"/embed/single-ai-ev/es?token={token}", headers={"accept": "text/html"})
    assert res.status_code == 200, res.text
    cfg = _extract_embed_config(res.text)
    assert cfg["audio_mode"] == "tts"
    assert cfg["tts_url"].endswith(f"/ws/tts/{room_id}/es/single-ai-ev-{room_id}-floor")


def test_ws_tts_accepts_embed_token_and_rejects_cross_event_embed_token():
    room_id = _seed_ai_embed_room("embed-tts-ws", lang_code="es")
    valid_tok = _embed_listener_token("embed-tts-ws")
    booth_id = f"embed-tts-ws-{room_id}-floor"
    with client.websocket_connect(f"/ws/tts/{room_id}/es/{booth_id}?token={valid_tok}") as ws:
        ws.portal.call(
            lambda: tts_manager.broadcast_bundle(
                room_id,
                "es",
                booth_id,
                b"\x01\x02\x03\x04",
                "seg-1",
                1,
                translation="Hola",
            )
        )
        frames: list[bytes] = []
        reader = threading.Thread(target=lambda: frames.append(ws.receive_bytes()), daemon=True)
        reader.start()
        reader.join(5.0)
        assert not reader.is_alive() and len(frames) == 1, "Timed out waiting for TTS bundle"
        assert b"Hola" in frames[0] and frames[0].endswith(b"\x01\x02\x03\x04")

    other_tok = _embed_listener_token("other-event")
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/tts/{room_id}/es/{booth_id}?token={other_tok}") as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003


def test_embed_room_scoped_token_enforces_room_on_page_and_ws():
    from portal.auth import create_embed_token

    async def setup() -> tuple[int, int]:
        async with get_session() as session:
            ev = await create_event(session, slug="scoped-ev", display_name="Scoped Event")
            r1 = await create_room(session, event_id=ev.id, display_name="Room 1")
            r2 = await create_room(session, event_id=ev.id, display_name="Room 2")
            r1.floor_translation_enabled = True
            r2.floor_translation_enabled = True
            session.add(
                RoomTranslationLanguage(room_id=r1.id, language_code="de", language_name="German", enabled=True)
            )
            session.add(
                RoomTranslationLanguage(room_id=r2.id, language_code="de", language_name="German", enabled=True)
            )
            await session.flush()
            return r1.id, r2.id

    r1_id, r2_id = anyio.run(setup)
    scoped_r1 = create_embed_token(event_slug="scoped-ev", room_id=r1_id)
    unscoped = create_embed_token(event_slug="scoped-ev")

    # Same-room /embed succeeds; cross-room /embed returns 403; unscoped works for both
    assert (
        client.get(f"/embed/scoped-ev/{r1_id}/de?token={scoped_r1}", headers={"accept": "text/html"}).status_code == 200
    )
    assert (
        client.get(f"/embed/scoped-ev/{r2_id}/de?token={scoped_r1}", headers={"accept": "text/html"}).status_code == 403
    )
    assert (
        client.get(f"/embed/scoped-ev/{r1_id}/de?token={unscoped}", headers={"accept": "text/html"}).status_code == 200
    )
    assert (
        client.get(f"/embed/scoped-ev/{r2_id}/de?token={unscoped}", headers={"accept": "text/html"}).status_code == 200
    )

    # Same-room /ws/captions connects; cross-room /ws/captions closes with 4003; unscoped works for both
    def _assert_caption_connects(booth_id: str, tok: str) -> None:
        payload = {"type": "caption", "status": "final", "text": "ok"}
        with client.websocket_connect(f"/ws/captions/{booth_id}?token={tok}") as ws:
            ws.portal.call(listener_manager.broadcast, booth_id, payload)
            got: list[dict] = []

            def read() -> None:
                for _ in range(5):
                    msg = ws.receive_json()
                    got.append(msg)
                    if msg.get("type") == "caption":
                        return

            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            reader.join(5.0)
            assert not reader.is_alive() and payload in got

    _assert_caption_connects(f"scoped-ev-{r1_id}-de", scoped_r1)

    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/captions/scoped-ev-{r2_id}-de?token={scoped_r1}") as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4003

    _assert_caption_connects(f"scoped-ev-{r2_id}-de", unscoped)

    # Same-room /ws/tts connects; cross-room /ws/tts closes with 4003; unscoped works for both
    with client.websocket_connect(f"/ws/tts/{r1_id}/de/scoped-ev-{r1_id}-floor?token={scoped_r1}"):
        pass

    with pytest.raises(WebSocketDisconnect) as tts_exc:
        with client.websocket_connect(f"/ws/tts/{r2_id}/de/scoped-ev-{r2_id}-floor?token={scoped_r1}") as ws:
            _expect_refusal(ws)
    assert tts_exc.value.code == 4003

    with client.websocket_connect(f"/ws/tts/{r2_id}/de/scoped-ev-{r2_id}-floor?token={unscoped}"):
        pass


def test_ws_tts_expired_embed_token_closes_with_4001_on_connect_and_continues_midstream(monkeypatch):
    from datetime import datetime, timedelta, timezone

    import jwt

    from portal.auth import LISTENER_TOKEN_KIND, create_listener_token
    from portal.config import settings

    room_id = _seed_ai_embed_room("tts-exp-ev", lang_code="es")
    booth_id = f"tts-exp-ev-{room_id}-floor"

    expired_tok = jwt.encode(
        {
            "sub": "exp-sub",
            "kind": LISTENER_TOKEN_KIND,
            "purpose": "embed",
            "event_slug": "tts-exp-ev",
            "iat": datetime.now(timezone.utc) - timedelta(hours=1),
            "exp": datetime.now(timezone.utc) - timedelta(seconds=10),
        },
        settings.effective_jwt_secret,
        algorithm="HS256",
    )
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect(f"/ws/tts/{room_id}/es/{booth_id}?token={expired_tok}") as ws:
            _expect_refusal(ws)
    assert exc_info.value.code == 4001

    # Mid-stream expiry during 5s recheck keeps live embed TTS sockets open
    valid_tok = _embed_listener_token("tts-exp-ev")
    orig_reauth = tts_manager.reauthorize_seconds
    tts_manager.reauthorize_seconds = 0.0
    try:
        import portal.auth as portal_auth

        def _expired_decode(_token: str):
            raise jwt.ExpiredSignatureError("Token expired mid-stream")

        with client.websocket_connect(f"/ws/tts/{room_id}/es/{booth_id}?token={valid_tok}") as ws:
            monkeypatch.setattr(portal_auth, "decode_token", _expired_decode)
            ws.portal.call(
                lambda: tts_manager.broadcast_bundle(
                    room_id,
                    "es",
                    booth_id,
                    b"\x01\x02",
                    "seg-exp",
                    1,
                    translation="Adios",
                )
            )
            frames: list[bytes] = []
            reader = threading.Thread(target=lambda: frames.append(ws.receive_bytes()), daemon=True)
            reader.start()
            reader.join(5.0)
            assert not reader.is_alive() and len(frames) == 1
            assert b"Adios" in frames[0] and frames[0].endswith(b"\x01\x02")

        monkeypatch.undo()

        # Non-embed listener token that expires mid-stream is still closed (4003) on recheck
        listener_tok = create_listener_token(event_slug="tts-exp-ev")
        with client.websocket_connect(f"/ws/tts/{room_id}/es/{booth_id}?token={listener_tok}") as ws:
            monkeypatch.setattr(portal_auth, "decode_token", _expired_decode)
            ws.portal.call(
                lambda: tts_manager.broadcast_bundle(
                    room_id,
                    "es",
                    booth_id,
                    b"\x03\x04",
                    "seg-exp-2",
                    2,
                    translation="Adios 2",
                )
            )
            with pytest.raises(WebSocketDisconnect) as non_embed_exc:
                _expect_refusal(ws)
            assert non_embed_exc.value.code == 4003
    finally:
        tts_manager.reauthorize_seconds = orig_reauth


def test_unhandled_exception_response_has_security_headers():
    @app.get("/__boom", include_in_schema=False)
    async def boom():
        raise RuntimeError("boom")

    try:
        res = TestClient(app, raise_server_exceptions=False).get("/__boom")
    finally:
        app.router.routes = [r for r in app.router.routes if getattr(r, "path", "") != "/__boom"]

    assert res.status_code == 500
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["content-security-policy"] == "frame-ancestors 'self'"


# ── Mission Control chooses who is live without joining (#1338) ───────────────


def _join_and_drain(ws, name, channel):
    ws.send_text(
        json.dumps(
            {
                "type": "booth:join",
                "display_name": name,
                "role": "interpreter",
                "language": "French",
                "channel_id": channel,
            }
        )
    )
    while True:
        msg = json.loads(ws.receive_text())
        if msg["type"] == "booth:joined":
            pid = msg["participant_id"]
            break
    assert json.loads(ws.receive_text())["type"] == "booth:state"
    return pid


def test_ws_mission_control_observer_makes_an_interpreter_live():
    booth = _ws_booth("mcobserver")
    channel = f"{booth}-audio"
    with (
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a,
        client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b,
    ):
        _ws_ready(ws_a, ws_b)
        pid_a = _join_and_drain(ws_a, "IntA", channel)
        pid_b = _join_and_drain(ws_b, "IntB", channel)
        ws_a.receive_text()  # IntB's join, as seen by IntA

        # Mission Control: an Admin's socket that never sends booth:join.
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_mc:
            _ws_ready(ws_mc)
            ws_mc.send_text(json.dumps({"type": "booth:set-active", "target_id": pid_b, "expected_active_id": pid_a}))
            # The observer gets the broadcast like everyone else, then a direct answer.
            state = json.loads(ws_mc.receive_text())
            assert json.loads(ws_mc.receive_text()) == state
            for ws in (ws_a, ws_b):
                seen = json.loads(ws.receive_text())
                assert seen["type"] == "booth:state"
                assert seen["state"]["active_interpreter_id"] == pid_b

            assert state["type"] == "booth:state"
            assert state["state"]["active_interpreter_id"] == pid_b
            assert {p["participant_id"] for p in state["state"]["participants"]} == {pid_a, pid_b}

            # A second click based on the old view is refused, not applied.
            ws_mc.send_text(json.dumps({"type": "booth:set-active", "target_id": pid_a, "expected_active_id": pid_a}))
            refused = json.loads(ws_mc.receive_text())
            assert refused["type"] == "booth:error"
            assert "just changed" in refused["message"]


def test_ws_observer_interpreter_cannot_choose_who_is_live():
    booth = _ws_booth("mcinterp")
    channel = f"{booth}-audio"
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a:
        _ws_ready(ws_a)
        _join_and_drain(ws_a, "IntA", channel)
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_b:
            _ws_ready(ws_b)
            pid_b = _join_and_drain(ws_b, "IntB", channel)
            ws_a.receive_text()

            cookie = _interpreter_cookie(event_slug="mcinterp", language_code="fr")
            with client.websocket_connect(f"/ws/booth/{booth}", cookies=cookie) as ws_obs:
                _ws_ready(ws_obs)
                ws_obs.send_text(json.dumps({"type": "booth:set-active", "target_id": pid_b}))
                msg = json.loads(ws_obs.receive_text())

    assert msg["type"] == "booth:error"
    assert "choose who is live" in msg["message"]


def test_ws_set_active_rejects_a_malformed_expected_active_id():
    with client.websocket_connect("/ws/booth/mc-bad-expected", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:set-active", "target_id": "x", "expected_active_id": 7}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"
    assert "expected_active_id" in msg["message"]


def test_ws_observer_gets_the_current_state_on_request():
    booth = _ws_booth("mcgetstate")
    channel = f"{booth}-audio"
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_a:
        _ws_ready(ws_a)
        pid_a = _join_and_drain(ws_a, "IntA", channel)
        with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws_mc:
            _ws_ready(ws_mc)
            ws_mc.send_text(json.dumps({"type": "booth:get-state"}))
            msg = json.loads(ws_mc.receive_text())

    assert msg["type"] == "booth:state"
    assert msg["state"]["active_interpreter_id"] == pid_a
    assert [p["participant_id"] for p in msg["state"]["participants"]] == [pid_a]


def test_ws_get_state_is_refused_without_a_booth_role():
    # A socket with no credentials stays connected but has no role in the booth.
    with client.websocket_connect(f"/ws/booth/{_ws_booth('mcnorole')}") as ws:
        ws.send_text(json.dumps({"type": "booth:get-state"}))
        msg = json.loads(ws.receive_text())

    assert msg["type"] == "booth:error"


def test_ws_get_state_does_not_create_a_booth_nobody_joined():
    from portal.globals import booths

    booth = "mcghost-1-fr"  # not in the booth registry
    with client.websocket_connect(f"/ws/booth/{booth}", cookies=_ws_auth()) as ws:
        ws.send_text(json.dumps({"type": "booth:get-state"}))
        # The ready check is answered first, so get-state sent nothing.
        ws.send_text(json.dumps({"type": "booth:ready-check"}))
        assert json.loads(ws.receive_text())["type"] == "booth:error"

    assert booths.get_booth_sync(booth) is None
