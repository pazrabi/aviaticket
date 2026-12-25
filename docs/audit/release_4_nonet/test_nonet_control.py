"""Control for nonet_rel4: each layer refuses on its own, and the real bot code path to Yandex is refused.

Every test that could reach the network runs under `sealed`: the C resolver and the plugin's real
connect/resolve functions are replaced with loud stubs, so if a layer were bypassed nothing could leave
the Mac: a stub would record the call and the test would fail.
"""
from __future__ import annotations

import _socket
import asyncio
import socket
import threading
import urllib.request

import httpx
import pytest

import nonet_rel4
from avia import yandex_ids


class NetworkTouched(AssertionError):
    pass


def _loud(calls, kind):
    def stub(*args, **kwargs):
        calls.append(f"{kind} {args[1:2] if kind == 'connect' else args[:1]}")
        raise NetworkTouched(f"{kind} called")
    return stub


@pytest.fixture
def sealed(monkeypatch):
    """Nothing below the plugin can run: resolver and connect are loud stubs."""
    calls: list[str] = []
    monkeypatch.setattr(_socket, "getaddrinfo", _loud(calls, "getaddrinfo"))
    for name, kind in (("_real_getaddrinfo", "getaddrinfo"), ("_real_gethostbyname", "gethostbyname"),
                       ("_real_gethostbyname_ex", "gethostbyname"), ("_real_connect", "connect"),
                       ("_real_connect_ex", "connect")):
        monkeypatch.setattr(nonet_rel4, name, _loud(calls, kind))
    return calls


@pytest.fixture
def sealed_connect(monkeypatch):
    """Only connect is a loud stub: IP literals still resolve locally, without DNS."""
    calls: list[str] = []
    monkeypatch.setattr(nonet_rel4, "_real_connect", _loud(calls, "connect"))
    monkeypatch.setattr(nonet_rel4, "_real_connect_ex", _loud(calls, "connect"))
    return calls


def _new(before):
    return nonet_rel4.refused[before:]


def test_plugin_is_installed():
    assert socket.getaddrinfo is nonet_rel4.guarded_getaddrinfo
    assert socket.gethostbyname is nonet_rel4.guarded_gethostbyname
    assert socket.gethostbyname_ex is nonet_rel4.guarded_gethostbyname_ex
    assert socket.socket.connect is nonet_rel4.guarded_connect
    assert socket.socket.connect_ex is nonet_rel4.guarded_connect_ex
    assert httpx.HTTPTransport.handle_request is nonet_rel4.guarded_handle
    assert httpx.AsyncHTTPTransport.handle_async_request is nonet_rel4.guarded_handle_async


def test_system_proxy_is_seen():
    # why layers 1 and 3 exist: with *_proxy unset httpx still mounts a proxy from macOS settings
    print("getproxies:", urllib.request.getproxies(), "ports:", sorted(nonet_rel4.PROXY_PORTS))
    assert urllib.request.getproxies(), "no system proxy: the layers stay on, the control just proves less"
    assert nonet_rel4.PROXY_PORTS


def test_sealed_stubs_fire(sealed):
    with pytest.raises(NetworkTouched):
        nonet_rel4._real_connect(socket.socket(), ("127.0.0.1", 9))
    assert sealed


def test_loop_getaddrinfo_is_refused(sealed):
    before = len(nonet_rel4.refused)

    async def lookup():
        return await asyncio.get_running_loop().getaddrinfo("suggests.avia.yandex.ru", 443)

    with pytest.raises(socket.gaierror):
        asyncio.run(lookup())
    assert [(layer, what) for layer, what, _ in _new(before)] == [("dns", "suggests.avia.yandex.ru")]
    assert sealed == []


def test_owner_bot_code_path_is_refused(sealed, tmp_path, monkeypatch):
    cache = tmp_path / "yandex_ids_cache.json"
    monkeypatch.setenv("YANDEX_IDS_CACHE", str(cache))
    yandex_ids.clear_cache()
    before = len(nonet_rel4.refused)
    try:
        with pytest.raises(RuntimeError, match="Ошибка сети"):
            asyncio.run(yandex_ids.resolve("KRR"))
    finally:
        yandex_ids.clear_cache()
    new = _new(before)
    # one try and one retry, both refused at the transport, the test named
    assert [(layer, what) for layer, what, _ in new] == [("httpx", "GET https://suggests.avia.yandex.ru/v2/avia")] * 2
    assert all("test_owner_bot_code_path_is_refused" in test for _, _, test in new)
    assert sealed == []
    assert not cache.exists()


def test_explicit_proxy_is_refused(sealed):
    before = len(nonet_rel4.refused)

    async def get():
        async with httpx.AsyncClient(proxy="http://127.0.0.1:9", timeout=1) as client:
            await client.get("https://travel.yandex.ru/avia/")

    with pytest.raises(httpx.ConnectError, match="nonet_rel4"):
        asyncio.run(get())
    assert [layer for layer, _, _ in _new(before)] == ["httpx"]
    assert sealed == []


def test_other_host_is_refused(sealed):
    before = len(nonet_rel4.refused)
    with pytest.raises(httpx.ConnectError, match="nonet_rel4"):
        httpx.post("https://hub.test/api/devices/x/fetch_jobs", timeout=1)
    assert [(layer, what) for layer, what, _ in _new(before)] == [
        ("httpx", "POST https://hub.test/api/devices/x/fetch_jobs")]
    assert sealed == []


def test_connect_to_outside_ip_is_refused(sealed_connect):
    before = len(nonet_rel4.refused)
    with pytest.raises(OSError):
        socket.create_connection(("192.0.2.1", 443), timeout=1)  # TEST-NET-1
    assert [(layer, what) for layer, what, _ in _new(before)] == [("connect", "192.0.2.1:443")]
    assert sealed_connect == []


def test_connect_to_system_proxy_is_refused(sealed_connect):
    port = min(nonet_rel4.PROXY_PORTS)
    before = len(nonet_rel4.refused)
    with pytest.raises(ConnectionRefusedError, match="system proxy"):
        socket.socket().connect(("127.0.0.1", port))
    assert [layer for layer, _, _ in _new(before)] == ["connect"]
    assert sealed_connect == []


def test_loopback_is_allowed():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    accepted = threading.Thread(target=lambda: server.accept()[0].close())
    accepted.start()
    before = len(nonet_rel4.refused)
    with socket.create_connection(("localhost", port), timeout=2):
        pass
    accepted.join(2)
    server.close()
    assert _new(before) == []
