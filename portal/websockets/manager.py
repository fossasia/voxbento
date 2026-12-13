from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.exc import SQLAlchemyError

import portal.webhooks.worker as _wh_worker
from portal.auth import WSAuthError, can_perform_role
from portal.booth_identity import make_booth_id, parse_booth_id
from portal.booth_on_air import (
    confirm_live_path,
    forget_live_paths,
    is_on_air,
    is_return_on_air,
    needs_confirm,
    output_path,
    refresh_live_paths,
)
from portal.booth_publish import (
    TICKET_TTL_SECS,
    end_left_path,
    end_publishers,
    issue_ticket,
    publish_path,
    publish_refusal,
    stop_booth_publish,
    take_booth_publishers,
    take_departed_publishers,
    take_replaced_publishers,
)
from portal.booth_state import ANY_ACTIVE, OUTPUTS, RETURN
from portal.config import settings
from portal.globals import booths
from portal.roles import ALL_ROLES, INTERPRETER, can_set_active
from portal.tasks import track_task
from portal.utils import _ensure_mediamtx_path
from portal.webhooks.events import BOOTH_INTERPRETER_JOINED


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


_PROCESS_START_TIME: datetime = utc_now()

WS_CLOSE_REVOKED: int = 4003
REASON_MEMBERSHIP_REMOVED: str = "Membership removed"
REASON_ACCOUNT_DEACTIVATED: str = "Account deactivated"
REASON_AUTH_REVOKED: str = "Authorization revoked"
REASON_SESSION_EXPIRED: str = "Session authorization expired"
REASON_INVITE_REVOKED: str = "Invitation revoked"
# The same session took this socket's place in the booth from another socket, e.g.
# another tab. Final for the client, so the two tabs do not take turns reclaiming it.
WS_CLOSE_SUPERSEDED: int = 4009
REASON_SUPERSEDED: str = "Booth opened elsewhere"


@dataclass
class Session:
    booth_id: str
    participant_id: str | None
    language: str | None
    channel_id: str
    # Role derived from the bearer cookie at WS connection time — never from client data.
    granted_role: str | None = None
    auth_payload: dict | None = None
    user_id: int | None = None
    invite_token_id: str | int | None = None
    revoked: bool = False
    # Key of the session that opened the socket (see portal.auth.booth_session_key); recorded at join.
    session_key: str | None = None
    issued_at: datetime = field(default_factory=utc_now)
    # Names this socket in the registry's participant record (Participant.connection_id).
    connection_id: str = field(default_factory=lambda: uuid4().hex)


class ConnectionManager:
    def __init__(
        self,
        *,
        max_epochs: int = 10000,
        cache_ttl_seconds: float = 5.0,
        close_timeout_seconds: float = 2.0,
    ) -> None:
        self._rooms: dict[str, set[WebSocket]] = {}
        # Keyed by id(ws) to avoid __hash__ issues with WebSocket objects
        self._sessions: dict[int, Session] = {}
        # Bounded LRU caches for user-wide and booth-specific revocation epochs.
        # Cleaned up / bounded to max_epochs so memory cannot grow without bound.
        self._max_epochs = max_epochs
        self._user_epochs: OrderedDict[int, int] = OrderedDict()
        self._booth_epochs: OrderedDict[tuple[int, str], int] = OrderedDict()
        # Injected batched membership checker: (booth_id, user_ids) -> set[int]
        self.membership_checker: Callable[[str, set[int]], Awaitable[set[int] | dict[int, str | None]]] | None = None
        self.token_checker: Callable[[str, set[str | int]], Awaitable[set[str | int]]] | None = None
        # Cache for allowed user_ids and token_ids per booth: booth_id -> (monotonic_timestamp, allowed_ids)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.close_timeout_seconds = close_timeout_seconds
        self._allowed_cache: dict[str, tuple[float, set[int]]] = {}
        self._token_allowed_cache: dict[str, tuple[float, set[str | int]]] = {}
        self._token_epochs: OrderedDict[str | int, int] = OrderedDict()
        self._token_booth_epochs: OrderedDict[tuple[str | int, str], int] = OrderedDict()

    def set_membership_checker(
        self, checker: Callable[[str, set[int]], Awaitable[set[int] | dict[int, str | None]]] | None
    ) -> None:
        """Inject an asynchronous batch membership checker."""
        self.membership_checker = checker

    def set_token_checker(
        self, checker: Callable[[str, set[str | int]], Awaitable[set[str | int]]] | None
    ) -> None:
        """Inject an asynchronous batch invite token checker."""
        self.token_checker = checker

    def token_revocation_epoch(self, token_id: str | int, booth_id: str | None = None) -> tuple[int, int]:
        """Return (token_wide_epoch, booth_specific_epoch) for this token and booth."""
        token_epoch = self._token_epochs.get(token_id, 0)
        booth_epoch = self._token_booth_epochs.get((token_id, booth_id), 0) if booth_id else 0
        return (token_epoch, booth_epoch)

    def _bump_token_epoch(self, token_id: str | int) -> None:
        val = self._token_epochs.get(token_id, 0) + 1
        self._token_epochs[token_id] = val
        self._token_epochs.move_to_end(token_id)
        if len(self._token_epochs) > self._max_epochs:
            self._token_epochs.popitem(last=False)

    def _bump_token_booth_epoch(self, token_id: str | int, booth_id: str) -> None:
        key = (token_id, booth_id)
        val = self._token_booth_epochs.get(key, 0) + 1
        self._token_booth_epochs[key] = val
        self._token_booth_epochs.move_to_end(key)
        if len(self._token_booth_epochs) > self._max_epochs:
            self._token_booth_epochs.popitem(last=False)

    def revoke_token_sessions(self, token_id: str | int, booth_id: str | None = None) -> list[WebSocket]:
        """Revoke authorization for all active sessions of an invite token (optionally scoped to a booth)."""
        if booth_id is None:
            self._bump_token_epoch(token_id)
            self._token_allowed_cache.clear()
        else:
            self._bump_token_booth_epoch(token_id, booth_id)
            self._token_allowed_cache.pop(booth_id, None)

        revoked: list[WebSocket] = []
        for room_sockets in list(self._rooms.values()):
            for ws in list(room_sockets):
                session = self._sessions.get(id(ws))
                if session is not None and session.invite_token_id is not None and str(session.invite_token_id) == str(token_id):
                    if booth_id is None or session.booth_id == booth_id:
                        session.granted_role = None
                        session.revoked = True
                        revoked.append(ws)
        return revoked

    async def close_token_sessions(
        self,
        token_id: str | int,
        booth_id: str | None = None,
        code: int = WS_CLOSE_REVOKED,
        reason: str = REASON_INVITE_REVOKED,
    ) -> None:
        """Revoke authorization, disconnect all matching active sessions of an invite token, and
        remove its participants whose socket had already dropped."""
        revoked_sockets = self.revoke_token_sessions(token_id, booth_id)
        if revoked_sockets:
            tasks = [self.close_session(ws, code=code, reason=reason) for ws in revoked_sockets]
            await asyncio.gather(*tasks, return_exceptions=True)
        await _remove_retained_participants(
            booths.remove_disconnected(invite_public_id=str(token_id), booth_id=booth_id)
        )

    def revocation_epoch(self, user_id: int, booth_id: str | None = None) -> tuple[int, int]:
        """Return (user_wide_epoch, booth_specific_epoch) for this user and booth."""
        user_epoch = self._user_epochs.get(user_id, 0)
        booth_epoch = self._booth_epochs.get((user_id, booth_id), 0) if booth_id else 0
        return (user_epoch, booth_epoch)

    def _bump_user_epoch(self, user_id: int) -> None:
        val = self._user_epochs.get(user_id, 0) + 1
        self._user_epochs[user_id] = val
        self._user_epochs.move_to_end(user_id)
        if len(self._user_epochs) > self._max_epochs:
            self._user_epochs.popitem(last=False)

    def _bump_booth_epoch(self, user_id: int, booth_id: str) -> None:
        key = (user_id, booth_id)
        val = self._booth_epochs.get(key, 0) + 1
        self._booth_epochs[key] = val
        self._booth_epochs.move_to_end(key)
        if len(self._booth_epochs) > self._max_epochs:
            self._booth_epochs.popitem(last=False)

    def add(self, ws: WebSocket, session: Session) -> None:
        self._rooms.setdefault(session.booth_id, set()).add(ws)
        self._sessions[id(ws)] = session

    def remove(self, ws: WebSocket) -> Session | None:
        session = self._sessions.pop(id(ws), None)
        if session:
            room = self._rooms.get(session.booth_id)
            if room is not None:
                room.discard(ws)
                if not room:
                    self._rooms.pop(session.booth_id, None)
        return session

    def get_session(self, ws: WebSocket) -> Session | None:
        return self._sessions.get(id(ws))

    def detach_participant(self, booth_id: str, participant_id: str, keep: WebSocket) -> list[WebSocket]:
        """Take *participant_id* away from every socket in the booth but *keep*.

        Called when a reconnect reclaims a participant that an older socket still
        holds (a half-open connection, or another tab of the same session). The
        old socket can no longer act as them, and leaves nobody behind when it closes.
        """
        detached = []
        for ws in list(self._rooms.get(booth_id, ())):
            session = self._sessions.get(id(ws))
            if ws is not keep and session is not None and session.participant_id == participant_id:
                session.participant_id = None
                detached.append(ws)
        return detached

    def revoke_session(self, ws: WebSocket) -> None:
        """Revoke authorization for a connected socket so it receives no further broadcasts."""
        session = self._sessions.get(id(ws))
        if session is not None:
            session.granted_role = None
            session.revoked = True

    def _force_abort_transport(self, ws: WebSocket) -> None:
        """Force-abort the underlying transport if available on timeout/unresponsive socket."""
        try:
            transport = getattr(ws, "transport", None) or getattr(ws, "_transport", None)
            if transport is not None and hasattr(transport, "abort"):
                transport.abort()
            elif transport is not None and hasattr(transport, "close"):
                transport.close()
            else:
                logger.warning("Could not force-abort revoked WebSocket: no usable transport")
        except Exception as exc:
            # Authorization is already revoked; transport cleanup must not undo it.
            logger.warning("Could not force-abort revoked WebSocket transport (%s)", type(exc).__name__)

    async def close_session(
        self,
        ws: WebSocket,
        code: int = WS_CLOSE_REVOKED,
        reason: str = REASON_AUTH_REVOKED,
        timeout: float | None = None,
    ) -> None:
        """Revoke authorization and disconnect the socket within a bounded timeout."""
        self.revoke_session(ws)
        t = timeout if timeout is not None else self.close_timeout_seconds
        try:
            try:
                await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=t)
            except asyncio.TimeoutError:
                logger.warning("Timed out after %ss closing booth session (code=%d, reason=%s)", t, code, reason)
                self._force_abort_transport(ws)
            except (WebSocketDisconnect, RuntimeError, OSError):
                # Already closing or the peer vanished; revocation above still holds.
                logger.debug("Booth session closed before revocation could notify it", exc_info=True)
            except Exception:
                logger.exception("Unexpected error closing booth session")
                self._force_abort_transport(ws)
        finally:
            self.remove(ws)

    def revoke_user_sessions(self, user_id: int, booth_id: str | None = None) -> list[WebSocket]:
        """Revoke authorization for all active sessions of a user (optionally scoped to a booth)."""
        # Bump first and unconditionally: a socket may not be registered yet,
        # and ws_booth compares this counter around manager.add().
        if booth_id is None:
            self._bump_user_epoch(user_id)
            self._allowed_cache.clear()
        else:
            self._bump_booth_epoch(user_id, booth_id)
            self._allowed_cache.pop(booth_id, None)

        revoked: list[WebSocket] = []
        for room_sockets in list(self._rooms.values()):
            for ws in list(room_sockets):
                session = self._sessions.get(id(ws))
                if session is not None and session.user_id == user_id:
                    if booth_id is None or session.booth_id == booth_id:
                        session.granted_role = None
                        session.revoked = True
                        revoked.append(ws)
        return revoked

    async def close_user_sessions(
        self,
        user_id: int,
        booth_id: str | None = None,
        code: int = WS_CLOSE_REVOKED,
        reason: str = REASON_AUTH_REVOKED,
    ) -> None:
        """Revoke authorization, disconnect all matching active sessions of a user, and remove
        their participants whose socket had already dropped."""
        revoked_sockets = self.revoke_user_sessions(user_id, booth_id)
        if revoked_sockets:
            tasks = [self.close_session(ws, code=code, reason=reason) for ws in revoked_sockets]
            await asyncio.gather(*tasks, return_exceptions=True)
        await _remove_retained_participants(booths.remove_disconnected(user_id=user_id, booth_id=booth_id))

    async def close_booth_sessions(
        self,
        booth_id: str,
        code: int = WS_CLOSE_REVOKED,
        reason: str = REASON_MEMBERSHIP_REMOVED,
        *,
        return_language_code: str | None = None,
    ) -> None:
        """Revoke authorization and disconnect all active sockets in a booth (e.g. booth deletion).

        Nobody may publish to the booth afterwards, so its broadcast is stopped before
        anything is awaited (refusing any outstanding publish ticket) and its MediaMTX
        sources are ended too, on its return path as well for a two-way booth (#1397).
        """
        booths.lock_broadcast_sync(booth_id)
        self._allowed_cache.pop(booth_id, None)
        room_sockets = list(self._rooms.get(booth_id, set()))
        for ws in room_sockets:
            self.revoke_session(ws)
        tasks = [self.close_session(ws, code=code, reason=reason) for ws in room_sockets]
        await asyncio.gather(*tasks, return_exceptions=True)
        await stop_booth_publish(booth_id, take_booth_publishers(booth_id), return_language_code=return_language_code)
        event_slug, room_id, _ = parse_booth_id(booth_id)
        await broadcast_channel_state(event_slug, room_id)

    async def broadcast(self, booth_id: str, message: dict) -> None:
        """Send *message* to booth members authorized for *booth_id*.

        Sockets are added to the room at WebSocket-connect time so late
        joiners observe membership changes, but delivery is limited to
        sockets whose session carries a supported role granted for this booth.
        A socket with no booth role (unauthenticated, holding only another
        booth's invitation, an unsupported role, or revoked) stays connected
        yet receives nothing.
        """
        room_snapshot = list(self._rooms.get(booth_id, set()))
        if not room_snapshot:
            return

        candidates: list[tuple[WebSocket, Session]] = []
        user_ids_to_check: set[int] = set()
        tokens_to_check: set[str | int] = set()

        for ws in room_snapshot:
            session = self._sessions.get(id(ws))
            if session is None or session.revoked or session.granted_role not in ALL_ROLES:
                continue
            candidates.append((ws, session))
            if session.user_id is not None:
                user_ids_to_check.add(session.user_id)
            elif session.invite_token_id is not None:
                tokens_to_check.add(session.invite_token_id)

        if not candidates:
            return

        # Pull layer: recheck current membership using one batched DB query
        allowed_user_ids: set[int] | None = None
        user_check_failed = False
        if self.membership_checker is not None and user_ids_to_check:
            now_mono = time.monotonic()
            cached = self._allowed_cache.get(booth_id)
            if (
                cached is not None
                and (now_mono - cached[0] < self.cache_ttl_seconds)
                and user_ids_to_check.issubset(cached[1])
            ):
                allowed_user_ids = cached[1]
            else:
                try:
                    res = await self.membership_checker(booth_id, user_ids_to_check)
                    if isinstance(res, dict):
                        allowed_user_ids = {uid for uid, r in res.items() if r in ALL_ROLES and r is not None}
                    else:
                        allowed_user_ids = set(res)
                    self._allowed_cache[booth_id] = (now_mono, allowed_user_ids)
                except Exception:
                    # Withhold this message but keep the sockets: a database blip must not
                    # disconnect every interpreter in the booth. Removals are pushed directly.
                    logger.exception("Membership check failed for booth %s; withholding message", booth_id)
                    user_check_failed = True

        # Pull layer: recheck current invite tokens using one batched DB query
        allowed_token_ids: set[str | int] | None = None
        token_check_failed = False
        if self.token_checker is not None and tokens_to_check:
            now_mono = time.monotonic()
            cached_tokens = self._token_allowed_cache.get(booth_id)
            if (
                cached_tokens is not None
                and (now_mono - cached_tokens[0] < self.cache_ttl_seconds)
                and tokens_to_check.issubset(cached_tokens[1])
            ):
                allowed_token_ids = cached_tokens[1]
            else:
                try:
                    res = await self.token_checker(booth_id, tokens_to_check)
                    allowed_token_ids = set(res)
                    self._token_allowed_cache[booth_id] = (now_mono, allowed_token_ids)
                except Exception:
                    logger.exception("Token check failed for booth %s; withholding message", booth_id)
                    token_check_failed = True

        valid_recipients: list[WebSocket] = []
        stale_user_sockets: list[WebSocket] = []
        stale_token_sockets: list[WebSocket] = []

        allowed_token_strs = {str(t) for t in allowed_token_ids} if allowed_token_ids is not None else None

        for ws, session in candidates:
            if (session.user_id is not None and user_check_failed) or (
                session.user_id is None and session.invite_token_id is not None and token_check_failed
            ):
                continue
            if session.user_id is not None and allowed_user_ids is not None:
                if session.user_id not in allowed_user_ids:
                    session.granted_role = None
                    session.revoked = True
                    stale_user_sockets.append(ws)
                    continue
            elif session.invite_token_id is not None and allowed_token_strs is not None:
                if str(session.invite_token_id) not in allowed_token_strs:
                    session.granted_role = None
                    session.revoked = True
                    stale_token_sockets.append(ws)
                    continue
            valid_recipients.append(ws)

        if stale_user_sockets:
            for ws in stale_user_sockets:
                self.revoke_session(ws)

            async def _close_stale_users(sockets: list[WebSocket]) -> None:
                await asyncio.gather(
                    *[
                        self.close_session(ws, code=WS_CLOSE_REVOKED, reason=REASON_MEMBERSHIP_REMOVED)
                        for ws in sockets
                    ],
                    return_exceptions=True,
                )

            asyncio.create_task(_close_stale_users(stale_user_sockets))

        if stale_token_sockets:
            for ws in stale_token_sockets:
                self.revoke_session(ws)

            async def _close_stale_tokens(sockets: list[WebSocket]) -> None:
                await asyncio.gather(
                    *[
                        self.close_session(ws, code=WS_CLOSE_REVOKED, reason=REASON_INVITE_REVOKED)
                        for ws in sockets
                    ],
                    return_exceptions=True,
                )

            asyncio.create_task(_close_stale_tokens(stale_token_sockets))

        if not valid_recipients:
            return

        payload = json.dumps(message)
        dead: list[WebSocket] = []
        for ws in valid_recipients:
            try:
                await ws.send_text(payload)
            except (WebSocketDisconnect, RuntimeError, OSError):
                dead.append(ws)
        for ws in dead:
            self.remove(ws)


# The only booth fields public listeners receive. The full booth state also
# carries participants and the interpreters' private chat, which must stay
# inside the booth.
_LISTENER_STATE_KEYS = (
    "booth_id",
    "event_slug",
    "room_id",
    "language_code",
    "broadcast_unlocked",
    "ingest_status",
    "on_air",
)


def listener_booth_state(state: dict) -> dict:
    """Return the listener-safe subset of a booth state dict, with whether the booth is on air."""
    full = {**state, "on_air": is_on_air(state)}
    return {key: full.get(key) for key in _LISTENER_STATE_KEYS}


def _current_listener_state(booth_id: str, fallback: dict | None = None) -> dict | None:
    """Listener-safe status read from the registry now, or from ``fallback`` if the booth is gone."""
    booth = booths.get_booth_sync(booth_id)
    if booth is not None:
        return listener_booth_state(booth.as_public_dict())
    return listener_booth_state(fallback) if fallback is not None else None


@dataclass
class _StateLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Operations holding or waiting on ``lock``.
    users: int = 0


class ListenerConnectionManager:
    def __init__(self) -> None:
        self._rooms: dict[str, set[WebSocket]] = {}
        # Last listener state sent per booth, so updates that only touch
        # interpreter-side fields (mic, chat, handoff) don't fan out to every listener.
        self._last_state: dict[str, dict] = {}
        # Serializes status sends per booth. Combined with reading the registry
        # inside the lock, overlapping updates can't deliver an older status last.
        # Entries only live while an operation holds or waits on them, so arbitrary
        # booth IDs from the captions endpoint don't accumulate.
        self._state_locks: dict[str, _StateLock] = {}
        self._anon_rooms: dict[str, set[WebSocket]] = {}

    def add(self, ws: WebSocket, booth_id: str, *, is_anonymous: bool = False) -> None:
        self._rooms.setdefault(booth_id, set()).add(ws)
        if is_anonymous:
            self._anon_rooms.setdefault(booth_id, set()).add(ws)

    def count_anonymous(self, booth_id: str) -> int:
        return len(self._anon_rooms.get(booth_id, set()))

    def try_reserve_anonymous(self, ws: WebSocket, booth_id: str, max_anon: int) -> bool:
        if max_anon <= 0:
            return False
        anon_set = self._anon_rooms.get(booth_id)
        if anon_set is not None and len(anon_set) >= max_anon:
            return False
        if anon_set is None:
            anon_set = set()
            self._anon_rooms[booth_id] = anon_set
        anon_set.add(ws)
        return True

    def cancel_reservation(self, ws: WebSocket, booth_id: str) -> None:
        anon_set = self._anon_rooms.get(booth_id, set())
        anon_set.discard(ws)
        if not anon_set:
            self._anon_rooms.pop(booth_id, None)

    def has_listeners(self, booth_id: str) -> bool:
        return bool(self._rooms.get(booth_id, set()))

    def has_any_listeners(self) -> bool:
        return bool(self._rooms)

    def remove(self, ws: WebSocket, booth_id: str) -> None:
        room = self._rooms.get(booth_id, set())
        room.discard(ws)
        if not room:
            self._rooms.pop(booth_id, None)
            self._last_state.pop(booth_id, None)

        anon_set = self._anon_rooms.get(booth_id, set())
        anon_set.discard(ws)
        if not anon_set:
            self._anon_rooms.pop(booth_id, None)

    @asynccontextmanager
    async def _state_lock(self, booth_id: str) -> AsyncIterator[None]:
        # No await between lookup and increment, so every operation that overlaps
        # an existing holder or waiter for this booth shares the same lock.
        entry = self._state_locks.setdefault(booth_id, _StateLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                del self._state_locks[booth_id]

    async def broadcast(self, booth_id: str, message: dict) -> None:
        payload = json.dumps(message)
        dead: list[WebSocket] = []
        for ws in list(self._rooms.get(booth_id, set())):
            try:
                await ws.send_text(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.remove(ws, booth_id)

    async def broadcast_booth_state(self, booth_id: str, state: dict) -> None:
        """Send listeners the booth's live/locked status if it changed since the last send.

        ``state`` is only used if the booth has left the registry; otherwise the
        newest status is read under the booth's lock.
        """
        async with self._state_lock(booth_id):
            if not self.has_listeners(booth_id):
                return
            listener_state = _current_listener_state(booth_id, state)
            if self._last_state.get(booth_id) == listener_state:
                return
            self._last_state[booth_id] = listener_state
            await self.broadcast(booth_id, {"type": "booth:state", "state": listener_state})

    async def refresh_booth_states(self) -> None:
        """Resend each watched booth's status if it changed, e.g. its stream appeared or went away."""
        for booth_id in list(self._rooms):
            booth = booths.get_booth_sync(booth_id)
            if booth is not None:
                await self.broadcast_booth_state(booth_id, booth.as_public_dict())

    async def send_booth_state(self, ws: WebSocket, booth_id: str) -> None:
        """Send one newly connected listener the booth's current status, if the booth exists."""
        async with self._state_lock(booth_id):
            listener_state = _current_listener_state(booth_id)
            if listener_state is not None:
                await ws.send_text(json.dumps({"type": "booth:state", "state": listener_state}))


logger = logging.getLogger(__name__)


class TTSConnectionManager:
    def __init__(self, reauthorize_seconds: float = 5.0, max_concurrent_authorizations: int = 4) -> None:
        self._rooms: dict[str, set[WebSocket]] = {}
        self._authorizers: dict[WebSocket, Callable[[], Awaitable[None]]] = {}
        # Rechecking on every bundle would cost one DB read per subscriber per segment, so a
        # subscriber is rechecked at most once per window, the same staleness the booth channel allows.
        self.reauthorize_seconds = reauthorize_seconds
        self._authorized_at: dict[WebSocket, float] = {}
        # Keeps a large audience from taking every pooled DB connection at once.
        self._authorization_slots = asyncio.Semaphore(max_concurrent_authorizations)
        # What each socket listens to and since when, for listening time (#1166).
        self._subscribed: dict[WebSocket, tuple[int, str, str, datetime]] = {}

    def _get_key(self, room_id: int, language_code: str, booth_id: str) -> str:
        return f"{room_id}-{language_code}-{booth_id}"

    def add(
        self,
        ws: WebSocket,
        room_id: int,
        language_code: str,
        booth_id: str,
        *,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        key = self._get_key(room_id, language_code, booth_id)
        self._rooms.setdefault(key, set()).add(ws)
        self._subscribed[ws] = (room_id, language_code, booth_id, datetime.now(tz=timezone.utc))
        if authorize is not None:
            self._authorizers[ws] = authorize

    def remove(self, ws: WebSocket, room_id: int, language_code: str, booth_id: str) -> None:
        self._authorizers.pop(ws, None)
        self._authorized_at.pop(ws, None)
        self._subscribed.pop(ws, None)
        key = self._get_key(room_id, language_code, booth_id)
        room = self._rooms.get(key, set())
        room.discard(ws)
        if not room:
            self._rooms.pop(key, None)

    def has_listeners(self, room_id: int, language_code: str, booth_id: str) -> bool:
        key = self._get_key(room_id, language_code, booth_id)
        return bool(self._rooms.get(key, set()))

    def subscriptions(self) -> list[tuple[WebSocket, int, str, str, datetime]]:
        """Every subscribed socket as ``(socket, room_id, language_code, booth_id, connected_at)``."""
        return [(ws, *subscription) for ws, subscription in self._subscribed.items()]

    async def broadcast_bundle(
        self,
        room_id: int,
        language_code: str,
        booth_id: str,
        audio_bytes: bytes,
        segment_id: str,
        seq: int,
        caption: str = "",
        translation: str = "",
        error: str | None = None,
        audio_pending: bool | None = None,
    ) -> None:
        key = self._get_key(room_id, language_code, booth_id)
        from portal.transcription.timing import timing_metadata

        header = {
            "segment_id": segment_id,
            "seq": seq,
            "caption": caption,
            "translation": translation,
            "error": error,
            "audio_pending": (not audio_bytes and error is None) if audio_pending is None else audio_pending,
            **timing_metadata(),
        }
        header_bytes = json.dumps(header).encode("utf-8")
        # Frame: [1-byte version][4-byte length L][L-bytes header][audio_bytes]
        frame = struct.pack(">BI", 1, len(header_bytes)) + header_bytes + audio_bytes

        sockets = [(ws, self._authorizers.get(ws)) for ws in list(self._rooms.get(key, set()))]
        check_failed = False

        async def deliver(ws: WebSocket, authorize: Callable[[], Awaitable[None]] | None) -> None:
            nonlocal check_failed
            try:
                if ws not in self._rooms.get(key, set()):
                    return
                if authorize is not None:
                    checked_at = self._authorized_at.get(ws)
                    if checked_at is None or time.monotonic() - checked_at >= self.reauthorize_seconds:
                        started = time.monotonic()
                        async with self._authorization_slots:
                            await authorize()
                        if ws in self._rooms.get(key, set()):
                            self._authorized_at[ws] = started
                if ws not in self._rooms.get(key, set()):
                    return
                await ws.send_bytes(frame)
            except WSAuthError:
                self.remove(ws, room_id, language_code, booth_id)
                try:
                    await asyncio.wait_for(ws.close(code=WS_CLOSE_REVOKED), timeout=2.0)
                except (WebSocketDisconnect, RuntimeError, OSError, TimeoutError):
                    pass
            except SQLAlchemyError:
                # Withhold this bundle but keep the socket, as the booth channel does: a database
                # blip must not disconnect the whole audience. The next bundle rechecks.
                check_failed = True
            except Exception:
                self.remove(ws, room_id, language_code, booth_id)

        await asyncio.gather(*(deliver(ws, authorize) for ws, authorize in sockets))
        if check_failed:
            logger.error("TTS authorization database check failed; withholding bundle for room %s", room_id)


manager = ConnectionManager()
listener_manager = ListenerConnectionManager()
tts_manager = TTSConnectionManager()


async def broadcast_booth_state(booth_id: str, state: dict) -> None:
    """Send the full state to the booth and the listener-safe status to its listeners."""
    await manager.broadcast(booth_id, {"type": "booth:state", "state": state})
    booth = booths.get_booth_sync(booth_id)
    if booth is not None and (
        listener_manager.has_listeners(booth_id)
        # A booth outputting into its return channel is heard on the room's floor feed.
        or (
            booth.outputs_into_return
            and listener_manager.has_listeners(make_booth_id(booth.event_slug, booth.room_id, "floor"))
        )
    ):
        current = booth.as_public_dict()
        if needs_confirm(current):
            # Off the handler's path: the check can take a moment while the publisher connects.
            task = asyncio.create_task(_confirm_and_resend(booth_id, output_path(current)))
            _go_live_checks.add(task)
            task.add_done_callback(_go_live_checks.discard)
            track_task(task)
    await listener_manager.broadcast_booth_state(booth_id, state)
    await broadcast_channel_state(state.get("event_slug"), state.get("room_id"))


# Running go-live checks, cancelled at shutdown before the shared HTTP client closes.
_go_live_checks: set[asyncio.Task] = set()


async def cancel_go_live_checks() -> None:
    checks = list(_go_live_checks)
    for task in checks:
        task.cancel()
    await asyncio.gather(*checks, return_exceptions=True)


async def _confirm_and_resend(booth_id: str, path: str) -> None:
    """Tell listeners a booth is on air as soon as MediaMTX shows its publisher."""
    if await confirm_live_path(path):
        booth = booths.get_booth_sync(booth_id)
        if booth is not None:
            await listener_manager.broadcast_booth_state(booth_id, booth.as_public_dict())
            await broadcast_channel_state(booth.event_slug, booth.room_id)


async def on_air_loop(interval_seconds: float = 2.0) -> None:
    """Keep listeners' on-air status in step with MediaMTX, reading the path list only while someone listens."""
    while True:
        try:
            if listener_manager.has_any_listeners():
                await refresh_live_paths()
                await listener_manager.refresh_booth_states()
                await refresh_channel_states()
            else:
                # Nobody to notify, so stop reading MediaMTX. A stale list must not decide the next listener's status.
                forget_live_paths()
        except Exception:  # noqa: BLE001 - the loop must outlive any single bad tick
            # Unknown again, so listeners fall back to the interpreter's own report until the next tick.
            forget_live_paths()
            logger.exception("booth_on_air loop_error")
        await asyncio.sleep(interval_seconds)


async def broadcast_transcription(booth_id: str, payload: str | dict):
    if isinstance(payload, str):
        # Legacy support and error handling
        text = payload
        if text.startswith("[Server overloaded") or text.startswith("[Transcription provider failed"):
            # Captions failing does not stop the interpreter's audio: ingest_status stays as it is.
            await manager.broadcast(booth_id, {"type": "booth:error", "message": text})
        else:
            msg = {"type": "caption", "status": "final", "text": text}
            await listener_manager.broadcast(booth_id, msg)
    else:
        # Aggregator payload
        await listener_manager.broadcast(booth_id, payload)


async def _handle_join(ws: WebSocket, session: Session, data: dict) -> None:
    """Handle a client joining a booth session.

    Validates client role and language parameters, initializes participant state,
    and broadcasts state updates to listeners.
    """
    display_name = data.get("display_name", "Interpreter")
    role = data.get("role", INTERPRETER)
    # Check these before they are used: a non-string role breaks the role lookup, and a falsy
    # non-string language (null, 0, false) would be replaced by the booth's language below.
    for name in ("role", "language"):
        if name in data and not isinstance(data[name], str):
            await ws.send_text(json.dumps({"type": "booth:error", "message": f"{name} must be a string."}))
            return
    language = data.get("language") or session.language
    if not language:
        await ws.send_text(
            json.dumps({"type": "booth:error", "message": "Language must be specified or configured for this booth."})
        )
        return
    channel_id = data.get("channel_id", f"{session.booth_id}-audio")
    participant_id = data.get("participant_id")
    if session.granted_role is None:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "No role assigned for this session."}))
        return
    if not can_perform_role(session.granted_role, role):
        await ws.send_text(
            json.dumps(
                {
                    "type": "booth:error",
                    "message": f"Your assigned role ({session.granted_role}) does not permit joining as {role}.",
                }
            )
        )
        return
    client_event = data.get("event_slug")
    if client_event is not None:
        try:
            await booths.validate_booth_event(session.booth_id, client_event)
        except PermissionError as exc:
            await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
            return
    # The booth ID names the room. A malformed one would create a booth with no
    # identity or MediaMTX path, so it is rejected whether or not room_id is sent.
    try:
        _, booth_room_id, _ = parse_booth_id(session.booth_id)
    except ValueError:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Invalid booth_id format."}))
        return
    room_id = data.get("room_id")
    # int() would turn 1.5, true or "1" into 1 (and fail on Infinity), so require a JSON integer.
    if room_id is not None and (isinstance(room_id, bool) or not isinstance(room_id, int)):
        await ws.send_text(json.dumps({"type": "booth:error", "message": "room_id must be an integer."}))
        return
    # A different room would give the booth another room's stream path if this
    # join is the one that creates it (#975).
    if room_id is not None and room_id != booth_room_id:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "room_id does not match this booth."}))
        return
    # Imported here: room setup imports this module by way of the transcription worker.
    from portal import room_setup

    # Read at each join, not when the socket opened: the booth's two-way setting may have changed since.
    seen_changes = booths.return_changes_sync(session.booth_id)
    try:
        return_language = await room_setup.load_booth_return_language(session.booth_id)
        read = True
    except SQLAlchemyError:
        # The booth keeps what it has: a database blip while someone joins must not switch a live
        # two-way booth back to its own channel.
        logger.warning("Could not read the return language of booth %s", session.booth_id, exc_info=True)
        return_language, read = None, False
    try:
        participant, state = await booths.join_participant(
            booth_id=session.booth_id,
            display_name=display_name,
            role=role,
            language=language,
            channel_id=channel_id,
            participant_id=participant_id,
            room_id=room_id,
            # Only this socket's own record may be re-claimed by ID.
            reclaim=participant_id is not None and participant_id == session.participant_id,
            joined_by=session.session_key,
            user_id=session.user_id,
            invite_public_id=str(session.invite_token_id) if session.invite_token_id is not None else None,
            connection_id=session.connection_id,
        )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    # Skipped too when an edit told the booth its return language while this read was in flight.
    if read and booths.return_changes_sync(session.booth_id) == (seen_changes or 0):
        code, name = return_language or (None, "")
        if await _set_return_language(session.booth_id, code, name):
            booth = booths.get_booth_sync(session.booth_id)
            state = booth.as_public_dict() if booth is not None else state
    for old_ws in manager.detach_participant(session.booth_id, participant.participant_id, keep=ws):
        track_task(asyncio.create_task(manager.close_session(old_ws, code=WS_CLOSE_SUPERSEDED, reason=REASON_SUPERSEDED)))
    session.participant_id = participant.participant_id
    session.language = language
    session.channel_id = channel_id
    # Broadcast on/off is a live, in-memory state owned exclusively by Mission
    # Control (the Go Live / Stop toggle). Joining or reloading the booth must
    # never change it, so we deliberately do NOT re-apply any persisted value
    # here — doing so would flip an interpreter live (or Mission Control to
    # "Stop") simply because they reconnected.
    await ws.send_text(
        json.dumps({"type": "booth:joined", "participant_id": participant.participant_id, "state": state})
    )
    await broadcast_booth_state(session.booth_id, state)

    if role == INTERPRETER:
        await _wh_worker.enqueue_webhook(
            BOOTH_INTERPRETER_JOINED,
            {
                "booth_id": session.booth_id,
                "participant_id": participant.participant_id,
                "display_name": display_name,
                "language": language,
            },
        )


async def _handle_leave(session: Session) -> None:
    if not session.participant_id:
        return
    state = await booths.leave_participant(
        session.booth_id,
        session.participant_id,
        session.language,
        session.channel_id,
        connection_id=session.connection_id,
    )
    session.participant_id = None
    departed = take_departed_publishers(session.booth_id, state)
    await end_publishers(departed)
    await broadcast_booth_state(session.booth_id, state)


async def _remove_retained_participants(removal: Awaitable[list[tuple[str, dict]]]) -> None:
    """Remove participants whose access was revoked while their socket was down, and tell their booths.

    Without this they would keep their place, and an active slot with live audio, until the
    reconnect or restart grace ran out, although they can no longer reconnect. Their WHIP
    session is ended as well: nothing else would stop it while their browser is unreachable.
    """
    removed = [(booth_id, state, take_departed_publishers(booth_id, state)) for booth_id, state in await removal]
    for booth_id, state, departed in removed:
        await end_publishers(departed)
        await broadcast_booth_state(booth_id, state)


def schedule_participant_expiry(booth_id: str, participant_id: str, connection_id: str | None, delay: float) -> None:
    """Remove the participant after *delay* seconds unless they reconnect first.

    Once the grace has run out they are no longer in the booth, so audio they still send is ended.
    """

    async def expire() -> None:
        await asyncio.sleep(delay)
        state = await booths.expire_participant(booth_id, participant_id, connection_id)
        if state is not None:
            departed = take_departed_publishers(booth_id, state)
            await end_publishers(departed)
            await broadcast_booth_state(booth_id, state)

    track_task(asyncio.create_task(expire(), name=f"booth-expire-{booth_id}"))


async def release_participant(session: Session, *, immediate: bool) -> None:
    """Handle the socket of a joined participant closing (TD-11).

    A dropped connection keeps the participant, and the active slot they hold,
    for ``booth_reconnect_grace_seconds`` so the same session can reclaim them;
    their WHIP audio goes to MediaMTX directly and keeps playing meanwhile.
    *immediate* (access revoked or changed) removes them at once and ends the
    WHIP session they opened, whatever state their browser is in (#1285).
    """
    participant_id = session.participant_id
    if not participant_id:
        return
    session.participant_id = None
    grace = settings.booth_reconnect_grace_seconds
    if immediate or grace <= 0:
        state = await booths.leave_participant(
            session.booth_id, participant_id, session.language, session.channel_id, connection_id=session.connection_id
        )
    else:
        state = await booths.disconnect_participant(session.booth_id, participant_id, session.connection_id)
        if state is None:
            return  # another socket holds them now
        schedule_participant_expiry(session.booth_id, participant_id, session.connection_id, grace)
    # Still in the booth during the grace, so this only claims a publisher who was removed.
    departed = take_departed_publishers(session.booth_id, state)
    await end_publishers(departed)
    await broadcast_booth_state(session.booth_id, state)


async def _handle_chat(ws: WebSocket, session: Session, data: dict) -> None:
    if not session.participant_id:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Join the booth before sending messages."}))
        return
    body = data.get("body", "")
    try:
        message, state = await booths.add_chat_message(
            session.booth_id, session.participant_id, body, session.language, session.channel_id
        )
    except ValueError as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    await manager.broadcast(session.booth_id, {"type": "booth:chat", "message": message})
    await broadcast_booth_state(session.booth_id, state)


async def _handle_set_active(ws: WebSocket, session: Session, data: dict) -> None:
    """Choose who is live, from inside the booth or from Mission Control.

    Mission Control watches without joining, so a socket that has not joined is
    allowed when the role the server granted it can set active. An optional
    ``expected_active_id`` (a participant ID, or null for nobody) refuses the
    change if someone else changed who is live first.
    """
    target_id = data.get("target_id")
    if not target_id or not isinstance(target_id, str):
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Missing target_id."}))
        return
    expected_active_id = data.get("expected_active_id", ANY_ACTIVE)
    if (
        expected_active_id is not ANY_ACTIVE
        and expected_active_id is not None
        and not isinstance(expected_active_id, str)
    ):
        await ws.send_text(
            json.dumps({"type": "booth:error", "message": "expected_active_id must be a string or null."})
        )
        return
    try:
        if session.participant_id:
            state = await booths.set_active_interpreter(
                session.booth_id,
                session.participant_id,
                target_id,
                session.language,
                session.channel_id,
                expected_active_id,
            )
        else:
            state = await booths.observer_set_active(
                session.booth_id, session.granted_role, target_id, expected_active_id
            )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    # End the audio of whoever was taken off air, even if their socket is down.
    replaced = take_replaced_publishers(session.booth_id, state.get("active_interpreter_id"))
    await end_publishers(replaced)
    # Broadcast first, so a requester that drops now cannot keep the booth from
    # hearing about the change. Then answer it directly: the broadcast skips
    # sockets whose membership check fails, and it would wait with no reply.
    await broadcast_booth_state(session.booth_id, state)
    await ws.send_text(json.dumps({"type": "booth:state", "state": state}))


async def _handle_get_state(ws: WebSocket, session: Session, _data: dict) -> None:
    """Send this socket the booth's current state.

    Mission Control watches without joining, so it never gets ``booth:joined``;
    it asks for this after (re)connecting so a change it missed while offline
    does not leave it acting on an old view of who is live.
    """
    if session.granted_role not in ALL_ROLES:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "You can't view this booth."}))
        return
    # Never create the booth here: nobody has joined, so there is nothing to
    # choose between, and a booth made now could keep a missing language.
    state = await booths.get_booth(session.booth_id)
    if state is not None:
        await ws.send_text(json.dumps({"type": "booth:state", "state": state}))


async def _handle_update_state(ws: WebSocket, session: Session, data: dict) -> None:
    if not session.participant_id:
        return
    try:
        state = await booths.update_participant_state(
            session.booth_id,
            session.participant_id,
            session.language,
            session.channel_id,
            mic_active=data.get("mic_active"),
            ingest_connected=data.get("ingest_connected"),
        )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    await broadcast_booth_state(session.booth_id, state)


async def _handle_request_publish_ticket(ws: WebSocket, session: Session, data: dict) -> None:
    """Issue a single-use WHIP ticket to the active interpreter (#783).

    Always answers with ``booth:publish-ticket`` so the client can match the reply
    to its pending request; a refusal carries ``error`` instead of ``ticket``.
    """
    reply: dict = {"type": "booth:publish-ticket"}
    if not session.participant_id:
        reply["error"] = "Join the booth before going live."
    else:
        try:
            await booths.check_publish_permission(
                session.booth_id, session.participant_id, session.language, session.channel_id
            )
            booth = booths.get_booth_sync(session.booth_id)
            if booth is None or not booth.broadcast_unlocked:
                raise PermissionError("Broadcast is stopped by Mission Control.")
            # Bound to the server's booth and the channel it outputs into now (#1397),
            # never to the client-supplied channel_id.
            path = publish_path(booth)
            refusal = publish_refusal(booth)
            if refusal:
                raise PermissionError(refusal)
        except (ValueError, PermissionError) as exc:
            reply["error"] = str(exc)
        else:
            if booth.outputs_into_return:
                # A return path may not exist yet, e.g. after a portal restart restored the direction.
                await _ensure_mediamtx_path(path)
            reply["ticket"] = issue_ticket(session.booth_id, session.participant_id, path)
            reply["expires_in"] = int(TICKET_TTL_SECS)
            reply["path"] = path
    await ws.send_text(json.dumps(reply))


async def _handle_set_broadcast_unlocked(ws: WebSocket, session: Session, data: dict) -> None:
    """Handle setting broadcast lock state for a booth session.

    Requires room coordinator or administrator privileges and a configured
    session language.
    """
    if not can_set_active(session.granted_role):
        await ws.send_text(
            json.dumps({"type": "booth:error", "message": "Only Room Coordinators can manage broadcast lock."})
        )
        return
    if not session.language:
        await ws.send_text(
            json.dumps({"type": "booth:error", "message": "Language must be specified or configured for this booth."})
        )
        return
    unlocked = data.get("unlocked")
    # bool() would turn "false" into True and a missing field into False, so a
    # malformed message could put the booth live or stop it by accident.
    if not isinstance(unlocked, bool):
        await ws.send_text(json.dumps({"type": "booth:error", "message": "unlocked must be a boolean."}))
        return
    try:
        state = await booths.set_broadcast_unlocked(session.booth_id, unlocked, session.language, session.channel_id)
        # Claimed before any await, so a later unlock and go-live cannot be stopped by this Stop.
        stopped = take_booth_publishers(session.booth_id) if not unlocked else []
        # Locking the booth must immediately stop everything tied to it: the
        # transcription worker (which pulls audio independently of any browser)
        # is torn down here so captions stop even if the interpreter's client is
        # unresponsive. Publisher mic/ingest state is already reset inside
        # set_broadcast_unlocked; the MediaMTX session is ended below.
        if not unlocked:
            # The WHIP session goes to MediaMTX directly; end it first so the audio
            # stops even if the interpreter's tab never tears it down, without
            # waiting for transcription cleanup or the broadcast.
            await stop_booth_publish(session.booth_id, stopped, only_while_locked=True)
            try:
                from portal.transcription.worker import stop_transcription_worker

                await stop_transcription_worker(session.booth_id)
            except Exception as e:
                logging.getLogger(__name__).warning(f"Failed to stop transcription on lock: {e}")
        await broadcast_booth_state(session.booth_id, state)
    except Exception as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))


async def _handle_initiate_handoff(ws: WebSocket, session: Session, _data: dict) -> None:
    if not session.participant_id:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Join the booth first."}))
        return
    try:
        state = await booths.initiate_handoff(
            session.booth_id, session.participant_id, session.language, session.channel_id
        )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    await broadcast_booth_state(session.booth_id, state)


async def _handle_accept_handoff(ws: WebSocket, session: Session, _data: dict) -> None:
    if not session.participant_id:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Join the booth first."}))
        return
    try:
        state = await booths.accept_handoff(
            session.booth_id, session.participant_id, session.language, session.channel_id
        )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    await broadcast_booth_state(session.booth_id, state)


async def _handle_cancel_handoff(ws: WebSocket, session: Session, _data: dict) -> None:
    if not session.participant_id:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Join the booth first."}))
        return
    try:
        state = await booths.cancel_handoff(
            session.booth_id, session.participant_id, session.language, session.channel_id
        )
    except (ValueError, PermissionError) as exc:
        await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
        return
    await broadcast_booth_state(session.booth_id, state)


# ── Two-way booths (#1397) ───────────────────────────────────────────────


# Held while a booth switches channel; weak, so a booth's lock goes once no switch holds it.
_output_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()


async def _handle_set_output(ws: WebSocket, session: Session, data: dict) -> None:
    """Switch a two-way booth between its own channel and the room's spoken language.

    The server records the new output, ends the booth's session on the channel it left
    (best effort, after the state change and before its broadcast), and tells everyone.
    The interpreter's browser sees its output change and publishes again with a fresh
    ticket bound to the new path.
    """
    output = data.get("output")
    if set(data) != {"type", "output"} or output not in OUTPUTS:
        await ws.send_text(json.dumps({"type": "booth:error", "message": "Send output as 'primary' or 'return'."}))
        return
    # Imported here: room setup imports this module by way of the transcription worker.
    from portal import floor_language, room_setup

    # One switch at a time per booth: a switch ends the publishers of the channel it left, which a
    # later switch may have gone back to while this one waited for MediaMTX.
    lock = _output_locks.get(session.booth_id)
    if lock is None:
        lock = _output_locks[session.booth_id] = asyncio.Lock()
    async with lock:
        return_changes = booths.return_changes_sync(session.booth_id)
        try:
            return_language = await room_setup.load_booth_return_language(session.booth_id)
            refusal = None
            if return_language is not None and output == RETURN:
                # A two-way booth's id parsed when its return language was read.
                _, room_id, language_code = parse_booth_id(session.booth_id)
                refusal = await floor_language.return_switch_error(room_id, language_code)
        except SQLAlchemyError:
            # Fail closed but keep the socket: a database blip must not disconnect the booth.
            logger.warning("Could not read the return language of booth %s", session.booth_id, exc_info=True)
            await ws.send_text(
                json.dumps({"type": "booth:error", "message": "Could not switch the channel. Try again."})
            )
            return
        if session.revoked:
            # Access ended while this waited: the dispatch loop checks it only before each message.
            return
        if return_language is None:
            await ws.send_text(json.dumps({"type": "booth:error", "message": "This booth is not two-way."}))
            return
        if refusal:
            await ws.send_text(json.dumps({"type": "booth:error", "message": refusal}))
            return
        try:
            state, previous_path = await booths.set_output(
                session.booth_id,
                session.participant_id,
                output,
                can_reassign=can_set_active(session.granted_role),
                return_language_code=return_language[0],
                return_language=return_language[1],
                return_changes=return_changes,
            )
        except (ValueError, PermissionError) as exc:
            await ws.send_text(json.dumps({"type": "booth:error", "message": str(exc)}))
            # A refused switch may still have recorded a newer return language: tell the booth.
            booth = booths.get_booth_sync(session.booth_id)
            if booth is not None and booth.return_changes != return_changes:
                await broadcast_booth_state(session.booth_id, booth.as_public_dict())
            return
        if previous_path is not None:
            if output == RETURN:
                await _ensure_mediamtx_path(state["output_mediamtx_path"])
            await end_left_path(session.booth_id, previous_path)
            # Read again: an edit or a Stop may have changed the booth while the kick was awaited.
            booth = booths.get_booth_sync(session.booth_id)
            state = booth.as_public_dict() if booth is not None else state
        await broadcast_booth_state(session.booth_id, state)


async def _set_return_language(booth_id: str, code: str | None, name: str) -> bool:
    """Record a booth's return language read from the database. Returns whether anything changed.

    A booth sent back to its own channel has its publisher on the return channel ended, as a switch does.
    """
    booth = booths.get_booth_sync(booth_id)
    left = booth.output_mediamtx_path if booth is not None and booth.outputs_into_return else None
    if not booths.set_return_language_sync(booth_id, code, name):
        return False
    if left is not None and booths.get_booth_sync(booth_id).output_mediamtx_path != left:
        await end_left_path(booth_id, left)
    return True


async def note_return_language(booth_id: str, code: str | None, name: str) -> None:
    """Tell a booth in memory its return language after it changed in the database."""
    if await _set_return_language(booth_id, code, name):
        # Read after the publisher was ended: the booth may have changed or been deleted meanwhile.
        booth = booths.get_booth_sync(booth_id)
        if booth is not None:
            await broadcast_booth_state(booth_id, booth.as_public_dict())


# Last channel:state sent to each floor caption feed, so unrelated booth changes don't fan out.
_last_channel_states: dict[str, dict] = {}
# Which booth held each room's return channel at the last check, by floor caption feed id.
_last_return_booths: dict[str, str | None] = {}
_NO_RETURN = {"return_on_air": False, "whep_url": None, "language_code": None}


def floor_channel_state(event_slug: str, room_id: int) -> dict:
    """What original-channel listeners need: whether a two-way booth is on air into the spoken language.

    Listener-safe: nothing about the booth's people, chat or handoff.
    """
    booth = booths.room_return_booth(event_slug, room_id)
    if booth is None:
        return dict(_NO_RETURN)
    on_air = is_return_on_air(booth.as_public_dict())
    return {
        "return_on_air": on_air,
        "whep_url": f"{settings.mediamtx_whip_base}/{booth.output_mediamtx_path}/whep" if on_air else None,
        "language_code": booth.output_language_code,
    }


async def broadcast_channel_state(event_slug: object, room_id: object) -> None:
    """Send the room's original-channel listeners its channel:state if it changed since the last send.

    When another booth takes or frees the room's return channel, the room's two-way booths are
    sent their state too, so their switch shows whether that channel is free.
    """
    if not isinstance(event_slug, str) or not event_slug or not isinstance(room_id, int):
        return
    floor_id = make_booth_id(event_slug, room_id, "floor")
    holder = booths.room_return_booth(event_slug, room_id)
    holder_id = holder.booth_id if holder is not None else None
    if _last_return_booths.get(floor_id) != holder_id:
        if holder_id is None:
            _last_return_booths.pop(floor_id, None)
        else:
            _last_return_booths[floor_id] = holder_id
        for booth in booths.room_booths(event_slug, room_id):
            if booth.return_language_code and booth.booth_id != holder_id:
                await manager.broadcast(booth.booth_id, {"type": "booth:state", "state": booth.as_public_dict()})
    async with listener_manager._state_lock(floor_id):
        if not listener_manager.has_listeners(floor_id):
            _last_channel_states.pop(floor_id, None)
            return
        current = floor_channel_state(event_slug, room_id)
        if _last_channel_states.get(floor_id, _NO_RETURN) == current:
            return
        _last_channel_states[floor_id] = current
        await listener_manager.broadcast(floor_id, {"type": "channel:state", "state": current})


async def refresh_channel_states() -> None:
    """Resend each watched floor feed its channel:state if it changed, e.g. the return stream went away."""
    for booth_id in list(listener_manager._rooms):
        try:
            event_slug, room_id, language_code = parse_booth_id(booth_id)
        except ValueError:
            continue
        if language_code == "floor":
            await broadcast_channel_state(event_slug, room_id)


async def send_channel_state(ws: WebSocket, booth_id: str) -> None:
    """Tell a newly connected original-channel listener whether a two-way booth is on air there.

    Sent even when none is: a listener reconnecting after the booth left still plays its return stream.
    """
    try:
        event_slug, room_id, language_code = parse_booth_id(booth_id)
    except ValueError:
        return
    if language_code != "floor":
        return
    floor_id = make_booth_id(event_slug, room_id, "floor")
    async with listener_manager._state_lock(floor_id):
        current = floor_channel_state(event_slug, room_id)
        if _last_channel_states.get(floor_id, _NO_RETURN) != current:
            # A change not broadcast yet: send it to the whole feed (this socket is already in it),
            # so recording it here can't make that broadcast skip the listeners connected earlier.
            _last_channel_states[floor_id] = current
            await listener_manager.broadcast(floor_id, {"type": "channel:state", "state": current})
        else:
            await ws.send_text(json.dumps({"type": "channel:state", "state": current}))
