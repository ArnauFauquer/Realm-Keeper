"""What is streamed out of S3 (a fake bucket whose bodies are botocore's own
StreamingBody). Run from backend/:  python -m pytest tests/test_storage.py
"""
import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from main import app
from routes import player
from services.auth_service import SESSION_COOKIE_NAME, create_session_token
from services.doc_backend import S3DocBackend
from services.doc_registry import observatory
from services.observatory import Observatory
from services.player_library import PlayerLibrary


def test_a_track_streams_whole_and_its_connection_is_released(fake_s3, monkeypatch):
    monkeypatch.setattr(player, "library", PlayerLibrary(S3DocBackend()))
    song = bytes(range(256)) * 1000   # several chunks
    fake_s3.objects["player/Album/song.mp3"] = song
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, create_session_token("gm@example.com"))
        response = client.get("/api/player/stream/Album/song.mp3")
    assert response.status_code == 200 and response.content == song
    assert fake_s3.last_stream.closed


def test_an_image_streams_whole_and_its_body_is_closed(fake_s3):
    fake_s3.objects["observatory/maps/1a2b3c4d-cave.png"] = b"png" * 50_000
    chunks, length = S3DocBackend().open("observatory/maps/1a2b3c4d-cave.png")
    assert length == 150_000 and b"".join(chunks) == b"png" * 50_000
    assert fake_s3.last_stream.closed


@pytest.mark.parametrize("path,seek", [
    ("/api/observatory/images/1a2b3c4d-cave.png", False),
    ("/api/player/stream/Album/song.mp3", False),
    ("/api/player/stream/Album/song.mp3", True),
])
@pytest.mark.parametrize("disconnect_on", ["http.disconnect", "http.response.start", "http.response.body"])
def test_s3_body_closes_on_disconnect(fake_s3, monkeypatch, path, seek, disconnect_on):
    store = S3DocBackend()
    monkeypatch.setattr(player, "library", PlayerLibrary(store))
    monkeypatch.setattr(observatory, "open_image", Observatory(store, {}).open_image)
    data = b"x" * (128 * 1024)
    fake_s3.objects["observatory/maps/1a2b3c4d-cave.png"] = data
    fake_s3.objects["player/Album/song.mp3"] = data

    # Uvicorn (ASGI 2.3) signals a disconnect through receive. In 2.4 a
    # send can fail before the first chunk or partway through the download.
    spec = "2.3" if disconnect_on == "http.disconnect" else "2.4"
    cookie = f"{SESSION_COOKIE_NAME}={create_session_token('gm@example.com')}"
    headers = [(b"cookie", cookie.encode())]
    if seek:
        headers.append((b"range", b"bytes=10-"))
    scope = {
        "type": "http", "asgi": {"spec_version": spec}, "method": "GET",
        "path": path, "query_string": b"", "headers": headers,
    }

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == (206 if seek else 200)
            assert fake_s3.last_stream.tell() == 0
        if message["type"] == disconnect_on:
            raise OSError("client disconnected")

    async def request():
        if spec == "2.3":
            await app(scope, receive, send)
        else:
            with pytest.raises(ClientDisconnect):
                await app(scope, receive, send)
        # Check before asyncio.run shuts down any unfinished generators.
        assert fake_s3.last_stream.closed

    asyncio.run(request())
