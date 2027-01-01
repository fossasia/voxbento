import asyncio
import json
import struct

import pytest

from portal.websockets import manager as manager_module
from portal.websockets.manager import ListenerConnectionManager, TTSConnectionManager


class MockWebSocket:
    def __init__(self):
        self.sent_messages = []

    async def send_bytes(self, data):
        self.sent_messages.append(data)


@pytest.mark.anyio
async def test_tts_binary_framing():
    manager = TTSConnectionManager()
    ws = MockWebSocket()

    manager.add(ws, 1, "es", "floor_1")

    # Send seq 1 bundle
    await manager.broadcast_bundle(
        room_id=1,
        language_code="es",
        booth_id="floor_1",
        audio_bytes=b"fakeaudio",
        segment_id="1234-uuid",
        seq=1,
        caption="hello",
        translation="hola",
        error=None,
    )

    assert len(ws.sent_messages) == 1
    frame = ws.sent_messages[0]

    # Verify version byte
    assert frame[0] == 1

    # Verify length header
    json_length = struct.unpack(">I", frame[1:5])[0]

    # Verify JSON content
    header_bytes = frame[5 : 5 + json_length]
    header = json.loads(header_bytes.decode("utf-8"))

    assert header["segment_id"] == "1234-uuid"
    assert header["seq"] == 1
    assert header["caption"] == "hello"
    assert header["translation"] == "hola"
    assert header["error"] is None

    # Verify audio content
    audio = frame[5 + json_length :]
    assert audio == b"fakeaudio"


@pytest.mark.anyio
async def test_tts_manager_does_not_buffer():
    manager = TTSConnectionManager()
    ws = MockWebSocket()

    manager.add(ws, 1, "es", "floor_1")

    # Send seq 2
    await manager.broadcast_bundle(
        room_id=1,
        language_code="es",
        booth_id="floor_1",
        audio_bytes=b"audio2",
        segment_id="uuid-2",
        seq=2,
        caption="world",
        translation="mundo",
        error=None,
    )

    # It should send immediately, frontend handles ordering now
    assert len(ws.sent_messages) == 1
    assert b"audio2" in ws.sent_messages[0]


class StalledWebSocket:
    """A listener that stopped reading: its sends never finish."""

    def __init__(self):
        self.closed_with = None

    async def send_bytes(self, data):
        await asyncio.Event().wait()

    async def send_text(self, data):
        await asyncio.Event().wait()

    async def close(self, code=1000, reason=None):
        self.closed_with = code


class TextWebSocket:
    def __init__(self):
        self.sent_messages = []

    async def send_text(self, data):
        self.sent_messages.append(data)


async def _wait_until(condition):
    while not condition():
        await asyncio.sleep(0)


@pytest.mark.anyio
async def test_stalled_listener_cannot_hold_up_a_caption_bundle(monkeypatch):
    monkeypatch.setattr(manager_module, "SOCKET_SEND_TIMEOUT", 0.05)
    manager = TTSConnectionManager()
    stalled, reading = StalledWebSocket(), MockWebSocket()
    manager.add(stalled, 1, "es", "floor_1")
    manager.add(reading, 1, "es", "floor_1")

    await asyncio.wait_for(manager.broadcast_bundle(1, "es", "floor_1", b"", "uuid-1", 1, "hello", "hola"), 1)

    assert len(reading.sent_messages) == 1
    assert [ws for ws, *_ in manager.subscriptions()] == [reading]
    await asyncio.wait_for(_wait_until(lambda: stalled.closed_with is not None), 1)
    assert stalled.closed_with == manager_module.WS_CLOSE_TRY_AGAIN_LATER


@pytest.mark.anyio
async def test_stalled_listener_cannot_hold_up_a_listener_broadcast(monkeypatch):
    monkeypatch.setattr(manager_module, "SOCKET_SEND_TIMEOUT", 0.05)
    manager = ListenerConnectionManager()
    stalled, reading = StalledWebSocket(), TextWebSocket()
    manager.add(stalled, "floor_1")
    manager.add(reading, "floor_1")

    await asyncio.wait_for(manager.broadcast("floor_1", {"type": "caption"}), 1)

    assert [json.loads(message) for message in reading.sent_messages] == [{"type": "caption"}]
    assert manager._rooms["floor_1"] == {reading}
    await asyncio.wait_for(_wait_until(lambda: stalled.closed_with is not None), 1)
    assert stalled.closed_with == manager_module.WS_CLOSE_TRY_AGAIN_LATER


@pytest.mark.anyio
async def test_a_slow_close_of_a_stalled_listener_is_not_cut_short(monkeypatch):
    # Cancelling the close would stop the server's own close timeout from aborting the connection.
    monkeypatch.setattr(manager_module, "SOCKET_SEND_TIMEOUT", 0.05)
    manager = TTSConnectionManager()
    release = asyncio.Event()

    class SlowClose(StalledWebSocket):
        async def close(self, code=1000, reason=None):
            await release.wait()
            self.closed_with = code

    stalled = SlowClose()
    manager.add(stalled, 1, "es", "floor_1")
    await asyncio.wait_for(manager.broadcast_bundle(1, "es", "floor_1", b"", "uuid-1", 1, "hello", "hola"), 1)
    # Longer than the close deadline this used to have.
    await asyncio.sleep(2.1)
    release.set()
    await asyncio.wait_for(_wait_until(lambda: stalled.closed_with is not None), 1)
    assert stalled.closed_with == manager_module.WS_CLOSE_TRY_AGAIN_LATER
