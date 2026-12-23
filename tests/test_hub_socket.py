"""Проверка всех вызовов хаба через настоящий локальный Unix-сокет."""

import asyncio
import json
import socket
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import anyio
import httpx
import pytest

from avia.bot import Bot
from avia.config import Settings, load_settings
from avia.droidhub import DroidhubError, _fetch_device_job, _fetch_device_snapshot

ORIGIN = "http://droidhub.invalid"


def test_unix_settings(monkeypatch):
    with pytest.raises(ValueError, match="DROIDHUB_UDS"):
        Settings(sites=[], droidhub_url=ORIGIN)
    with pytest.raises(ValueError, match="DROIDHUB_UDS"):
        Settings(sites=[], droidhub_uds="relative.sock")
    monkeypatch.setenv("DROIDHUB_UDS", "/run/avia-droidhub/hub.sock")
    assert load_settings().droidhub_uds == "/run/avia-droidhub/hub.sock"


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="нужен Unix-сокет")
async def test_real_socket_transport_reconnect_and_cancel(monkeypatch):
    requests = []
    broken = False

    async def no_tcp(*args, **kwargs):
        pytest.fail("Запрос к локальному хабу ушёл в сеть")

    monkeypatch.setattr(anyio, "connect_tcp", no_tcp)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")

    async def handle(reader, writer):
        raw = await reader.readuntil(b"\r\n\r\n")
        lines = raw.decode("ascii").splitlines()
        method, path, _ = lines[0].split()
        headers = dict(line.lower().split(": ", 1) for line in lines[1:] if line)
        await reader.readexactly(int(headers.get("content-length", 0)))
        requests.append((method, path, headers["authorization"]))
        status = 200
        if path == "/api/devices":
            data = [{"status": "online"}]
        elif path.endswith("/fetch_jobs"):
            data = {"job_id": "job1"}
        elif method == "GET":
            status = 503 if broken else 200
            data = {"state": "done", "responses": [], "next": 0}
        else:
            data = {"text": "OK", "finished": True, "json_responses": []}
        body = json.dumps(data).encode()
        writer.write(
            f"HTTP/1.1 {status} Test\r\nContent-Type: application/json\r\n"
            f"Connection: close\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with TemporaryDirectory(dir="/tmp") as directory:
        path = f"{directory}/hub.sock"
        settings = Settings(sites=[], droidhub_url=ORIGIN, droidhub_token="test-only", droidhub_uds=path)
        bot = SimpleNamespace(s=settings)
        with pytest.raises(httpx.ConnectError):
            await Bot._fetch_hub_devices(bot)
        async with await asyncio.start_unix_server(handle, path):
            assert await Bot._fetch_hub_devices(bot) == [{"status": "online"}]
            snap, done = await _fetch_device_snapshot(settings, "fixture", "https://example.test/")
            assert done and snap.text == "OK"
            snap, done, _ = await _fetch_device_job(settings, "fixture", "https://example.test/")
            assert done and snap.text == "OK"
            broken = True
            with pytest.raises(DroidhubError):
                await _fetch_device_job(settings, "fixture", "https://example.test/")
            assert requests[-1][:2] == ("DELETE", "/api/fetch_jobs/job1")
        with pytest.raises(httpx.ConnectError):
            await Bot._fetch_hub_devices(bot)
        async with await asyncio.start_unix_server(handle, path):
            assert await Bot._fetch_hub_devices(bot) == [{"status": "online"}]
        assert all(auth == "bearer test-only" for _, _, auth in requests)
