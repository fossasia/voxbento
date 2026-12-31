"""The data VoxBento sends in booth webhooks."""

from __future__ import annotations

from datetime import datetime, timezone

from portal.booth_identity import parse_booth_id


def booth_payload(booth_id: str, **data: object) -> dict:
    """Name the booth, the event and room it belongs to, and when it happened, next to *data*."""
    try:
        event_slug, room_id, language_code = parse_booth_id(booth_id)
    except ValueError:
        place = {}
    else:
        place = {"event_slug": event_slug, "room_id": room_id, "language_code": language_code}
    return {"booth_id": booth_id, **place, "occurred_at": datetime.now(timezone.utc).isoformat(), **data}
