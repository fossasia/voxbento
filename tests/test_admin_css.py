from __future__ import annotations

import re
from pathlib import Path

CSS_DIR = Path(__file__).resolve().parent.parent / "portal" / "static" / "css"


def _rules(css_file: str = "admin.css"):
    css = re.sub(r"/\*.*?\*/", "", (CSS_DIR / css_file).read_text(encoding="utf-8"), flags=re.S)
    return [(selector.strip(), body) for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)]


def _declarations(body):
    return {name.strip(): value.strip() for name, value in (d.split(":", 1) for d in body.split(";") if ":" in d)}


def _values_on(class_name, prop, css_file: str = "admin.css"):
    """Every value a stylesheet gives ``prop`` on an element with ``class_name``, in source order.

    Covers the plain class and any selector whose last part adds to it (``div.x``, ``.x.y``, ``.x:hover``),
    so an override anywhere in the cascade is seen, not only the first matching rule.
    """
    targets = re.compile(rf"\.{re.escape(class_name)}(?![\w-])")
    return [
        declarations[prop]
        for selector, body in _rules(css_file)
        if prop in (declarations := _declarations(body))
        and any(targets.search(re.split(r"[\s>+~]+", item.strip())[-1]) for item in selector.split(","))
    ]


def _rule(selector: str, css_file: str = "admin.css"):
    """The declarations of the last rule written for exactly this selector."""
    found = [_declarations(body) for rule_selector, body in _rules(css_file) if rule_selector == selector]
    assert found, f"{selector} not found in {css_file}"
    return found[-1]


def _position(selector: str, css_file: str = "admin.css") -> int:
    """Where the last rule written for exactly this selector sits in the stylesheet (later wins on a tie)."""
    found = [i for i, (rule_selector, _body) in enumerate(_rules(css_file)) if rule_selector == selector]
    assert found, f"{selector} not found in {css_file}"
    return found[-1]


def test_ai_settings_panel_is_not_held_to_the_narrow_room_panel_width():
    # The room page panels are capped, and the AI settings panel opts out with the wide modifier (#1444).
    assert _rule(".room-panel")["max-width"] == "920px"
    assert _rule(".room-panel--wide")["max-width"] == "none"
    # Both are one class, so they tie on specificity and the later rule wins: the modifier must come after the cap.
    assert _position(".room-panel--wide") > _position(".room-panel")
    # Its model fields follow the service fields beside them; every other page keeps the 420px cap.
    assert _rule("#room-panel-ai .room-model")["max-width"] == "none"
    assert _rule(".room-model")["max-width"] == "420px"


def test_scrolling_data_table_contains_its_visually_hidden_headers():
    # A visually hidden header label is position: absolute. Unless the table that scrolls is
    # positioned, the label is placed against the page and makes the whole page scroll sideways.
    scrolling = [
        declarations
        for selector, body in _rules()
        if selector == ".data-table" and (declarations := _declarations(body)).get("overflow-x") in {"auto", "scroll"}
    ]
    assert scrolling, ".data-table scroll rule not found in admin.css"
    for declarations in scrolling:
        assert declarations.get("position") == "relative"
    # No later or more specific rule may take that back.
    assert set(_values_on("data-table", "position")) == {"relative"}


def test_modal_overlay_stacks_above_scrolling_tables():
    # Scrolling tables are positioned on phones, so an overlay that relied on page order would
    # be drawn under a table that comes after it in the page.
    z_indexes = _values_on("custom-modal-overlay", "z-index")
    assert z_indexes, ".custom-modal-overlay has no z-index in admin.css"
    for z_index in z_indexes:
        assert z_index.isdigit() and int(z_index) > 0, z_index


def _rules_in_order():
    """``(max-width in px or None, selector, body)`` for each rule, in source order, ``@media (max-width)`` included."""
    css = re.sub(r"/\*.*?\*/", "", (CSS_DIR / "admin.css").read_text(encoding="utf-8"), flags=re.S)
    found = []
    pattern = r"@media\s*\(max-width:\s*(\d+)px\)\s*\{((?:[^{}]*\{[^{}]*\})*)\s*\}|([^{}]+)\{([^{}]*)\}"
    for width, inner, selector, body in re.findall(pattern, css):
        if width:
            found += [(int(width), sel.strip(), b) for sel, b in re.findall(r"([^{}]+)\{([^{}]*)\}", inner)]
        else:
            found.append((None, selector.strip(), body))
    return found


def test_room_header_stays_on_the_left_when_the_page_header_stacks():
    # Narrow screens stack .page-header into a column. The room page's header also has
    # align-items: flex-end (to line up its title and buttons in a row), which in a column
    # pushes the room name and its buttons to the right edge.
    rules = _rules_in_order()
    stacks_at = [
        width
        for width, selector, body in rules
        if width and selector == ".page-header" and _declarations(body).get("flex-direction") == "column"
    ]
    assert stacks_at, ".page-header no longer stacks on narrow screens"
    # Check every width where a rule can change, so a later or narrower rule can't undo the fix.
    for screen in {w for w, *_ in rules if w and w <= max(stacks_at)}:
        applied = [
            _declarations(body)["align-items"]
            for width, selector, body in rules
            if selector == ".room-header" and "align-items" in _declarations(body) and (width or screen) >= screen
        ]
        assert applied and applied[-1] == "flex-start", screen


def test_long_emails_wrap_in_all_display_components():
    expected = {
        "account-area.css": {".aa-notice-text": {"overflow-wrap": "anywhere"}},
        "admin.css": {
            ".mini-list li > span:first-child": {"min-width": "0", "overflow-wrap": "anywhere"},
            ".data-table.dev-accounts-table td.dev-accounts-cell-email": {
                "white-space": "normal",
                "overflow-wrap": "anywhere",
            },
            ".ha-email-cell": {"white-space": "normal", "overflow-wrap": "anywhere"},
            ".ud-email": {"overflow-wrap": "anywhere"},
        },
        "auth.css": {
            ".login-card--centered .login-message": {"overflow-wrap": "anywhere"},
            ".login-email-display": {"overflow-wrap": "anywhere"},
            ".login-prompt": {"overflow-wrap": "anywhere"},
        },
        "oauth-consent.css": {".auth-card-header-text p.auth-signed-in": {"overflow-wrap": "anywhere"}},
    }

    for css_file, selectors in expected.items():
        rules = {selector: _declarations(body) for selector, body in _rules(css_file)}
        for selector, declarations in selectors.items():
            assert selector in rules, f"{selector} missing from {css_file}"
            for prop, value in declarations.items():
                assert rules[selector].get(prop) == value, f"{selector} in {css_file}"
