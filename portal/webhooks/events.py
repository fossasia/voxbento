from __future__ import annotations

"""Single source of truth for webhook event types emitted by VoxBento.

Webhooks allow third-party systems to subscribe to events in real time.
Subscriptions accept only registered event types defined here.
"""

# Room and event changes, sent by portal.webhooks.room_changes to the apps connected to the event
ROOM_CREATED = "room.created"
ROOM_UPDATED = "room.updated"
ROOM_DELETED = "room.deleted"
EVENT_DELETED = "event.deleted"
# An Event owner disconnected the app from the event
CONNECTION_REVOKED = "connection.revoked"

# What happens in a booth while it is in use
SESSION_STATUS_CHANGED = "session.status_changed"
BOOTH_TRANSCRIPTION_STARTED = "booth.transcription.started"
BOOTH_TRANSCRIPTION_STOPPED = "booth.transcription.stopped"
BOOTH_INTERPRETER_JOINED = "booth.interpreter.joined"
BOOTH_INTERPRETER_LEFT = "booth.interpreter.left"
BOOTH_LIVE_STARTED = "booth.live.started"
BOOTH_LIVE_STOPPED = "booth.live.stopped"

ALL_WEBHOOK_EVENTS: tuple[str, ...] = (
    ROOM_CREATED,
    ROOM_UPDATED,
    ROOM_DELETED,
    EVENT_DELETED,
    CONNECTION_REVOKED,
    SESSION_STATUS_CHANGED,
    BOOTH_TRANSCRIPTION_STARTED,
    BOOTH_TRANSCRIPTION_STOPPED,
    BOOTH_INTERPRETER_JOINED,
    BOOTH_INTERPRETER_LEFT,
    BOOTH_LIVE_STARTED,
    BOOTH_LIVE_STOPPED,
)

SUPPORTED_EVENT_TYPES: frozenset[str] = frozenset(ALL_WEBHOOK_EVENTS)


def validate_event_types(event_types: list[str]) -> list[str]:
    """Validate that event_types is non-empty and contains only supported events.

    Returns deduplicated and sorted list of valid event types.
    Raises ValueError with a clear message on validation failure.
    """
    if not event_types:
        raise ValueError("event_types cannot be empty")

    unsupported = sorted(set(event_types) - SUPPORTED_EVENT_TYPES)
    if unsupported:
        unsupported_str = ", ".join(unsupported)
        supported_str = ", ".join(sorted(SUPPORTED_EVENT_TYPES))
        raise ValueError(f"Unsupported event types: {unsupported_str}. Supported event types are: {supported_str}")

    return sorted(set(event_types))
