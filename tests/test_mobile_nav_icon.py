"""Mobile navigation toggle shows the correct icon class (#1663)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_close_icon_uses_plain_hidden_not_important():
    """The close icon must use ``hidden``, not ``!hidden``, so JS classList.toggle works."""
    html = (ROOT / "portal" / "templates" / "home.html").read_text()
    match = re.search(r'<svg[^>]*id=["\']menu-icon-close["\'][^>]*>', html)
    assert match, "menu-icon-close SVG not found in home.html"
    tag = match.group(0)
    # Extract the class attribute value
    cls_match = re.search(r'class=["\']([^"\']*)["\']', tag)
    assert cls_match, "menu-icon-close has no class attribute"
    classes = cls_match.group(1).split()
    assert "hidden" in classes, "menu-icon-close must start hidden"
    assert "!hidden" not in classes, "menu-icon-close must not use !hidden (breaks classList.toggle)"


def test_open_icon_starts_visible():
    """The open (hamburger) icon must NOT start hidden."""
    html = (ROOT / "portal" / "templates" / "home.html").read_text()
    match = re.search(r'<svg[^>]*id=["\']menu-icon-open["\'][^>]*>', html)
    assert match, "menu-icon-open SVG not found"
    tag = match.group(0)
    cls_match = re.search(r'class=["\']([^"\']*)["\']', tag)
    assert cls_match
    classes = cls_match.group(1).split()
    assert "hidden" not in classes, "menu-icon-open should start visible"
    assert "!hidden" not in classes, "menu-icon-open should start visible"


def test_js_toggles_icons_and_has_escape_handler():
    """home.js toggles both icons and handles Escape to close."""
    js = (ROOT / "portal" / "static" / "js" / "home.js").read_text()
    # Icon toggling
    assert 'iconOpen?.classList.toggle("hidden")' in js or "iconOpen?.classList.toggle('hidden')" in js
    assert 'iconClose?.classList.toggle("hidden")' in js or "iconClose?.classList.toggle('hidden')" in js
    # Escape key handler
    assert "Escape" in js, "home.js should handle Escape key to close mobile menu"
