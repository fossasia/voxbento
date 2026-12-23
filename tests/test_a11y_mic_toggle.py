"""Mic toggle button has aria-pressed for accessibility (#1455)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_toggle_mic_has_aria_pressed_in_template():
    """The #toggle-mic button in the interpreter booth template starts with aria-pressed."""
    html = (ROOT / "portal" / "templates" / "interpreter_booth.html").read_text()
    # Find the toggle-mic button tag
    match = re.search(r"<button[^>]*id=['\"]toggle-mic['\"][^>]*>", html)
    assert match, "toggle-mic button not found in template"
    tag = match.group(0)
    assert "aria-pressed=" in tag, f"toggle-mic button missing aria-pressed: {tag}"


def test_render_mic_controls_updates_aria_pressed():
    """renderMicControls in interpreter-booth.js sets aria-pressed alongside aria-label."""
    js = (ROOT / "portal" / "static" / "js" / "interpreter-booth.js").read_text()
    # Verify both aria-label and aria-pressed are set in the same function
    fn_match = re.search(r"function renderMicControls\(\)\s*\{([\s\S]*?)(?=\nfunction )", js)
    assert fn_match, "renderMicControls function not found"
    fn_body = fn_match.group(1)
    assert "aria-label" in fn_body, "renderMicControls does not set aria-label"
    assert "aria-pressed" in fn_body, "renderMicControls does not set aria-pressed"
    # The value should track the inverse of micMuted (pressed = mic is on = not muted)
    assert "!state.micMuted" in fn_body, "aria-pressed should reflect !state.micMuted"
