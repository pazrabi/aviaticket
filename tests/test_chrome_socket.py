"""Протокол выделенного канала Chromium на настоящих Unix-сокетах."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import date

import pytest

from avia import chrome_worker as worker
from avia.config import ChromeWorker, load_sites, parse_chrome_workers
from avia.models import Query

NODE = ChromeWorker("bulgaria", "unix:bulgaria", ("city_travel", "ttravel"))
SITES = {s.name: s for s in load_sites()}
Q = Query("MOW", "LED", date(2027, 2, 12))


def test_unix_target():
    raw = json.dumps({NODE.name: {"target": NODE.target, "sites": NODE.sites}})
    assert parse_chrome_workers(raw, list(SITES.values())) == (NODE,)
    assert NODE.socket_path == "/run/avia-chrome-bulgaria/worker.sock"
    assert ChromeWorker("nj", "avia-nj", NODE.sites).socket_path is None


@pytest.mark.parametrize("target", [
    "unix:", "unix:../x", "unix:/run/docker.sock", "unix:a/b", "unix:foo:bar",
    "unix:-oProxy", "unix:" + "a" * 64, "unix:city\n", "unix: a", None,
])
def test_no_arbitrary_socket(target):
    with pytest.raises(ValueError):
        ChromeWorker(NODE.name, target, NODE.sites)


@pytest.fixture
def path(tmp_path, monkeypatch):
    sock = str(tmp_path / "w.sock")
    monkeypatch.setattr(ChromeWorker, "socket_path", property(lambda self: sock))
    monkeypatch.setattr(worker, "_remote", lambda *args: pytest.fail("unexpected SSH"))
    return sock


@asynccontextmanager
async def serve(path, handler):
    accepted = asyncio.get_running_loop().create_future()

    async def accept(reader, writer):
        accepted.set_result(asyncio.current_task())
        try:
            await handler(reader, writer)
        finally:
            writer.close()

    async with await asyncio.start_unix_server(accept, path) as server:
        yield
        server.close()
        task = await asyncio.wait_for(accepted, 2)
        await asyncio.wait_for(task, 2)


@pytest.mark.asyncio
async def test_reconnect_after_recreated_socket_and_large_reply(path):
    for site_name in NODE.sites:
        site = SITES[site_name]
        with pytest.raises(worker.Unavailable):
            await worker.collect(NODE, site, Q, None)

        async def handler(reader, writer, site=site):
            writer.write(worker.READY)
            assert await reader.readline() == worker._request(site, Q, None)
            writer.write(worker._encode({"blocked": False, "text": "RUB", "payloads": [["u", "x" * 400000]]}))
            await writer.drain()
            assert await reader.read() == b""

        async with serve(path, handler):
            snap = await worker.collect(NODE, site, Q, None)
            assert snap.desktop and snap.text == "RUB" and len(snap.json_payloads[0][1]) == 400000
            if site_name == "ttravel":
                assert snap.url.startswith("https://t-travel.ru/")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["eof", "wrong", "timeout", "short"])
async def test_unavailable_before_accept(path, mode, monkeypatch):
    monkeypatch.setattr(worker, "READY_TIMEOUT", 0.1)

    async def handler(reader, writer):
        if mode == "wrong":
            writer.write(b"x" * len(worker.READY))
        if mode == "short":
            writer.write(worker.READY[:5])
        if mode != "timeout":
            writer.write_eof()
        assert await reader.read() == b""

    async with serve(path, handler):
        with pytest.raises(worker.Unavailable):
            await worker.collect(NODE, SITES["city_travel"], Q, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    b"", b'{"blocked":true}', b'{"error":"job_failed"}\n', b"bad\n", b"x" * 300 + b"\n",
])
async def test_failure_after_accept_never_resubmitted(path, reply, monkeypatch):
    monkeypatch.setattr(worker, "MAX_REPLY", 256)

    async def handler(reader, writer):
        writer.write(worker.READY)
        assert await reader.readline()
        writer.write(reply)

    async with serve(path, handler):
        with pytest.raises(worker.WorkerError):
            await worker.collect(NODE, SITES["ttravel"], Q, None)


@pytest.mark.asyncio
async def test_cancel_closes_socket(path):
    accepted = asyncio.Event()

    async def handler(reader, writer):
        writer.write(worker.READY)
        assert await reader.readline()
        accepted.set()
        assert await reader.read() == b""

    async with serve(path, handler):
        task = asyncio.create_task(worker.collect(NODE, SITES["ttravel"], Q, None))
        await asyncio.wait_for(accepted.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
