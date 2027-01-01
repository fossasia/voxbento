"""Opt-in real WHIP -> MediaMTX -> RTSP -> PCM test, no cloud API or production.

MEDIAMTX_TEST_BINARY=/path/to/mediamtx uv run pytest tests/test_program_ingest_media.py -v
Requires MediaMTX 1.18.2 and an FFmpeg build with the WHIP muxer.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import shutil
import socket
from pathlib import Path

import httpx
import pytest
import uvicorn

from fastapi_app import app
from portal import globals as pg
from portal import program_ingest as ingest
from portal.auth import ADMIN_CSRF_COOKIE, create_user_token, decode_token, generate_admin_csrf_token
from portal.config import settings
from portal.database import configure, create_user, dispose, get_session, init_db
from portal.models import Event, Room
from portal.transcription.process import FfmpegProcess

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(not os.environ.get("MEDIAMTX_TEST_BINARY"), reason="Native media smoke test is opt-in"),
]


_RESERVED_PORTS: set[int] = set()


def free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    try:
        for _ in range(count):
            while True:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
                if port not in _RESERVED_PORTS:
                    _RESERVED_PORTS.add(port)
                    sockets.append(sock)
                    ports.append(port)
                    break
                sock.close()
    finally:
        for sock in sockets:
            sock.close()
    return ports


def free_port() -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            if port not in _RESERVED_PORTS:
                _RESERVED_PORTS.add(port)
                return port


async def test_native_whip_auth_decode_revoke(tmp_path, monkeypatch, caplog):
    assert shutil.which("ffmpeg")
    # The decoder logs raw FFmpeg stderr at DEBUG.
    caplog.set_level(logging.WARNING, logger="portal.transcription.process")
    configure(f"sqlite+aiosqlite:///{tmp_path}/test.db")
    await init_db()
    http_port, api_port, whip_port, rtsp_port, ice_port = free_ports(5)
    hook_secret = secrets.token_urlsafe(32)
    monkeypatch.setattr(settings, "program_ingest_enabled", True)
    monkeypatch.setattr(settings, "program_relay_enabled", False)
    monkeypatch.setattr(settings, "mediamtx_auth_hook_secret", hook_secret)
    monkeypatch.setattr(settings, "mediamtx_api_base", f"http://127.0.0.1:{api_port}")
    monkeypatch.setattr(settings, "program_ingest_disconnect_grace_secs", 0)
    async with get_session() as session:
        admin = await create_user(
            session,
            email="native-admin@example.com",
            display_name="Native Admin",
            email_verified=True,
            is_admin=True,
        )
        event = Event(slug="native", display_name="Native")
        session.add(event)
        await session.flush()
        room = Room(event_id=event.id, display_name="Native", floor_source="program_ingest")
        session.add(room)
    config = tmp_path / "media.yml"
    config.write_text(f"""logLevel: warn
authMethod: http
authHTTPAddress: http://127.0.0.1:{http_port}/internal/media-auth?key={hook_secret}
authHTTPExclude:
  - action: api
  - action: read
api: yes
apiAddress: 127.0.0.1:{api_port}
rtspAddress: 127.0.0.1:{rtsp_port}
rtspTransports: [tcp]
rtmp: no
srt: no
hls: no
webrtcAddress: 127.0.0.1:{whip_port}
webrtcLocalUDPAddress: 127.0.0.1:{ice_port}
webrtcAdditionalHosts: [127.0.0.1]
pathDefaults:
  overridePublisher: no
paths:
  all_others:
""")
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=http_port, lifespan="off", log_level="error"))
    server_task = asyncio.create_task(server.serve())
    media_log = (tmp_path / "media.log").open("wb")
    media = await asyncio.create_subprocess_exec(
        os.environ["MEDIAMTX_TEST_BINARY"], str(config), stdout=media_log, stderr=media_log
    )
    encoder = None
    try:
        admin_token = create_user_token(user_id=admin.id, email=admin.email, is_admin=True)
        csrf_token = generate_admin_csrf_token(str(decode_token(admin_token)["jti"]))
        async with (
            httpx.AsyncClient(timeout=5, trust_env=False) as media_client,
            httpx.AsyncClient(
                timeout=5,
                trust_env=False,
                cookies={"user_token": admin_token, ADMIN_CSRF_COOKIE: csrf_token},
                headers={"X-CSRF-Token": csrf_token},
            ) as admin_client,
        ):
            pg.shared_http_client = media_client
            for _ in range(100):
                try:
                    response = await media_client.get(f"{settings.mediamtx_api_base}/v3/paths/list")
                    if response.status_code == 200 and server.started:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.1)
            else:
                pytest.fail(
                    f"Startup timed out (portal started={server.started}, MediaMTX returncode={media.returncode})"
                )
            url = f"http://127.0.0.1:{http_port}/admin/events/{event.id}/rooms/{room.id}/program-ingest"
            response = await admin_client.post(url, json={"action": "enable"})
            assert response.status_code == 200, f"Program ingest enable failed (HTTP {response.status_code})"
            token = response.json()["secret"]
            path = f"native/{room.id}/floor"

            async def publish(secret):
                return await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-re",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:sample_rate=48000",
                    "-ac",
                    "2",
                    "-c:a",
                    "libopus",
                    "-f",
                    "whip",
                    "-authorization",
                    secret,
                    f"http://127.0.0.1:{whip_port}/{path}/whip",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )

            invalid = await publish("invalid")
            await asyncio.wait_for(invalid.wait(), 15)
            assert invalid.returncode != 0
            encoder = await publish(token)
            for _ in range(100):
                ready = await ingest.media_path(path)
                if ready and ready.ready:
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail(
                    f"WHIP did not publish (FFmpeg returncode={encoder.returncode}, MediaMTX returncode={media.returncode})"
                )
            assert "Opus" in ready.tracks
            async with FfmpegProcess(f"rtsp://127.0.0.1:{rtsp_port}/{path}", "16000", "native-test") as decoder:
                pcm = await asyncio.wait_for(decoder.stdout.readexactly(32000), 15)
                assert len(pcm) == 32000 and any(pcm)
            response = await admin_client.post(url, json={"action": "revoke"})
            assert response.status_code == 200, f"Program ingest revoke failed (HTTP {response.status_code})"
            for _ in range(30):
                ready = await ingest.media_path(path)
                if not ready or not ready.ready:
                    break
                await asyncio.sleep(0.1)
            assert not ready or not ready.ready
            # Native MediaMTX must reject the previously accepted credential.
            invalid = await publish(token)
            await asyncio.wait_for(invalid.wait(), 15)
            assert invalid.returncode != 0
            log_text = (tmp_path / "media.log").read_text()
            if token in log_text or hook_secret in log_text:
                pytest.fail("MediaMTX logged a test credential")
    finally:
        for process in [encoder, media]:
            if process and process.returncode is None:
                process.terminate()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), 5)
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        media_log.close()
        server.should_exit = True
        await asyncio.wait_for(server_task, 5)
        pg.shared_http_client = None
        ingest.health.clear()
        ingest.failures.clear()
        await dispose()
