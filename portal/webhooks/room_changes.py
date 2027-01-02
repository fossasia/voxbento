"""Tell connected apps when an event's rooms or languages change.

Rooms and booths are edited in many places: the setup page, the admin pages, the portal API and API v1.
Instead of a call in each of them, the database session notices the change and saves the webhook
deliveries in the same transaction. A change that is rolled back therefore sends nothing, and a saved
change is never lost between the commit and the queue.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import event as sa_event
from sqlalchemy import exists, inspect, select
from sqlalchemy.orm import Session

from portal.models import (
    DBBooth,
    Event,
    OAuthClient,
    OAuthToken,
    Room,
    RoomTranslationLanguage,
    WebhookDelivery,
    WebhookSubscription,
)
from portal.webhooks.events import EVENT_DELETED, ROOM_CREATED, ROOM_DELETED, ROOM_UPDATED

_PENDING = "webhook_room_changes"

# What an app can read and set with the API v1 room endpoints. Other columns, like the ingest state and the
# caption counter, change all the time while a room is live.
_WATCHED: dict[type, tuple[str, ...]] = {
    Room: (
        "display_name",
        "eventyay_room_id",
        "floor_language_code",
        "floor_transcription_enabled",
        "floor_transcription_provider",
        "floor_transcription_model",
        "floor_translation_enabled",
        "floor_translation_provider",
        "floor_translation_model",
    ),
    DBBooth: ("room_id", "language_code", "language_name"),
    RoomTranslationLanguage: ("language_code", "enabled"),
}


@dataclass
class _Changes:
    """What one transaction did to rooms and events, by database id."""

    created: set[int] = field(default_factory=set)
    updated: set[int] = field(default_factory=set)
    # Read while the row still exists: the notice is built after it was deleted.
    deleted_rooms: dict[int, tuple[int, dict]] = field(default_factory=dict)
    deleted_events: dict[int, tuple[str, list[int]]] = field(default_factory=dict)


class ChangeTrackingSession(Session):
    """A session that queues webhook deliveries for the rooms it changes."""


def _pending(session: Session) -> _Changes:
    return session.info.setdefault(_PENDING, _Changes())


def _was_edited(obj: object) -> bool:
    attrs = inspect(obj).attrs
    return any(attrs[name].history.has_changes() for name in _WATCHED[type(obj)])


@sa_event.listens_for(ChangeTrackingSession, "before_flush")
def _note_deleted_events(session: Session, _flush_context, _instances) -> None:
    # Deleting an event deletes its OAuth tokens, which say who is connected, so look that up first.
    gone = [obj for obj in session.deleted if isinstance(obj, Event)]
    gone += [
        obj
        for obj in session.dirty
        if isinstance(obj, Event) and obj.deleted_at is not None and inspect(obj).attrs.deleted_at.history.has_changes()
    ]
    for event in gone:
        with session.no_autoflush:
            subscribers = _subscribers(session, event.id, EVENT_DELETED)
        _pending(session).deleted_events[event.id] = (event.slug, subscribers)


@sa_event.listens_for(ChangeTrackingSession, "after_flush")
def _note_changed_rooms(session: Session, _flush_context) -> None:
    for obj in session.new:
        if isinstance(obj, Room):
            _pending(session).created.add(obj.id)
        elif isinstance(obj, (DBBooth, RoomTranslationLanguage)):
            _pending(session).updated.add(obj.room_id)
    for obj in session.dirty:
        if type(obj) in _WATCHED and _was_edited(obj):
            _pending(session).updated.add(obj.id if isinstance(obj, Room) else obj.room_id)
    for obj in session.deleted:
        if isinstance(obj, Room):
            notice = {"room_id": obj.id, "eventyay_room_id": obj.eventyay_room_id, "name": obj.display_name}
            _pending(session).deleted_rooms[obj.id] = (obj.event_id, notice)
        elif isinstance(obj, (DBBooth, RoomTranslationLanguage)):
            _pending(session).updated.add(obj.room_id)


@sa_event.listens_for(ChangeTrackingSession, "after_rollback")
def _forget(session: Session) -> None:
    session.info.pop(_PENDING, None)


@sa_event.listens_for(ChangeTrackingSession, "before_commit")
def _queue_deliveries(session: Session) -> None:
    # Also called when a savepoint is released, but the notices belong to the whole transaction.
    if session.in_nested_transaction():
        return
    session.flush()
    changes: _Changes | None = session.info.pop(_PENDING, None)
    if changes is None:
        return

    for slug, subscribers in changes.deleted_events.values():
        _queue(session, subscribers, EVENT_DELETED, {"event_slug": slug})
    # A savepoint may have undone a change noted above, so go by what is in the database now.
    for room_id, (event_id, notice) in changes.deleted_rooms.items():
        slug = _live_event_slug(session, event_id)
        if slug and not session.scalar(select(exists().where(Room.id == room_id))):
            _queue(session, _subscribers(session, event_id, ROOM_DELETED), ROOM_DELETED, {"event_slug": slug, **notice})
    for room_id in sorted((changes.created | changes.updated) - changes.deleted_rooms.keys()):
        row = session.execute(
            select(Room.event_id, Room.eventyay_room_id, Room.display_name).where(Room.id == room_id)
        ).first()
        slug = _live_event_slug(session, row.event_id) if row else None
        if slug:
            event_type = ROOM_CREATED if room_id in changes.created else ROOM_UPDATED
            notice = {"room_id": room_id, "eventyay_room_id": row.eventyay_room_id, "name": row.display_name}
            _queue(session, _subscribers(session, row.event_id, event_type), event_type, {"event_slug": slug, **notice})


def queue_for_event(session: Session, event_id: int, event_type: str, client_id: int) -> None:
    """Tell one connected app something about the whole event, as part of the current transaction."""
    slug = _live_event_slug(session, event_id)
    if slug:
        _queue(session, _subscribers(session, event_id, event_type, client_id), event_type, {"event_slug": slug})


def _live_event_slug(session: Session, event_id: int) -> str | None:
    return session.scalar(select(Event.slug).where(Event.id == event_id, Event.deleted_at.is_(None)))


def _subscribers(session: Session, event_id: int, event_type: str, client_id: int | None = None) -> list[int]:
    """Subscriptions of the apps that are connected to this event, or of just one of them.

    Other apps must not learn about its rooms.
    """
    connected = exists().where(
        OAuthClient.developer_account_id == WebhookSubscription.developer_account_id,
        OAuthToken.client_id == OAuthClient.id,
        OAuthToken.event_id == event_id,
        OAuthToken.revoked.is_(False),
        *([] if client_id is None else [OAuthClient.id == client_id]),
    )
    rows = session.execute(
        select(WebhookSubscription.id, WebhookSubscription.event_types).where(
            WebhookSubscription.is_active.is_(True), connected
        )
    )
    return [row.id for row in rows if event_type in row.event_types]


def _queue(session: Session, subscribers: list[int], event_type: str, notice: dict) -> None:
    payload = {**notice, "occurred_at": datetime.now(timezone.utc).isoformat()}
    session.add_all(
        WebhookDelivery(subscription_id=subscription_id, event_type=event_type, payload=payload, status="pending")
        for subscription_id in subscribers
    )
