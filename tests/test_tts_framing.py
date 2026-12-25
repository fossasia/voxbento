import asyncio
import json
import struct

import pytest

from portal.websockets.manager import TTSConnectionManager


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


def test_text_only_subscribers_do_not_count_as_audio_listeners():
    """A socket opened with AI voice off reads the translation but wants no speech (#1411)."""
    manager = TTSConnectionManager()
    reader, hearer = MockWebSocket(), MockWebSocket()

    manager.add(reader, 1, "es", "floor_1", wants_audio=False)
    assert manager.has_listeners(1, "es", "floor_1")
    assert not manager.has_audio_listeners(1, "es", "floor_1")

    manager.add(hearer, 1, "es", "floor_1")
    assert manager.has_audio_listeners(1, "es", "floor_1")
    assert not manager.has_audio_listeners(1, "fr", "floor_1")

    manager.remove(hearer, 1, "es", "floor_1")
    assert not manager.has_audio_listeners(1, "es", "floor_1")

    # Reconnecting the same socket with AI voice on makes it an audio listener again.
    manager.add(reader, 1, "es", "floor_1", wants_audio=True)
    assert manager.has_audio_listeners(1, "es", "floor_1")

    manager.remove(reader, 1, "es", "floor_1")
    assert not manager.has_listeners(1, "es", "floor_1")
    assert not manager._text_only


@pytest.mark.anyio
async def test_speech_stage_skips_text_only_subscribers():
    """Text bundles reach everyone; the speech bundle reaches only sockets that play it (#1411)."""
    manager = TTSConnectionManager()
    reader, hearer = MockWebSocket(), MockWebSocket()
    manager.add(reader, 1, "es", "floor_1", wants_audio=False)
    manager.add(hearer, 1, "es", "floor_1")

    await manager.broadcast_bundle(1, "es", "floor_1", b"", "uuid-3", 3, "hello", "hola", None, audio_pending=True)
    assert len(reader.sent_messages) == len(hearer.sent_messages) == 1
    reader_header, reader_audio = _decode(reader.sent_messages[0])
    hearer_header, _ = _decode(hearer.sent_messages[0])
    # Both read the translation; only the socket that plays speech is told to wait for it.
    assert reader_header["translation"] == hearer_header["translation"] == "hola"
    assert reader_header["caption"] == "hello"
    assert reader_header["audio_pending"] is False
    assert hearer_header["audio_pending"] is True
    assert reader_audio == b""

    await manager.broadcast_bundle(1, "es", "floor_1", b"speech", "uuid-3", 3, "hello", "hola", None, audio_only=True)
    assert len(reader.sent_messages) == 1
    assert len(hearer.sent_messages) == 2
    speech_header, speech_audio = _decode(hearer.sent_messages[1])
    assert speech_header["translation"] == "hola"
    assert speech_audio == b"speech"


def _decode(frame: bytes) -> tuple[dict, bytes]:
    length = struct.unpack(">I", frame[1:5])[0]
    return json.loads(frame[5 : 5 + length]), frame[5 + length :]
