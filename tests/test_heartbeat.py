"""Тесты внешнего heartbeat-пинга работоспособности."""
from __future__ import annotations

import pytest

from avia.heartbeat import HeartbeatPinger


class _Resp:
    def __init__(self, status_code: int = 200):
        self.status_code = status_code


class _FakeHttp:
    def __init__(self, result=None, exc: Exception | None = None):
        self.calls: list[str] = []
        self.result = result or _Resp(200)
        self.exc = exc

    async def get(self, url: str, timeout: float = 10.0):
        self.calls.append(url)
        if self.exc is not None:
            raise self.exc
        return self.result


@pytest.mark.asyncio
async def test_heartbeat_disabled_when_url_empty():
    http = _FakeHttp()
    p = HeartbeatPinger("", http)
    assert not p.enabled
    assert not await p.ping_if_due(now=1000.0)
    assert http.calls == []


@pytest.mark.asyncio
async def test_heartbeat_pings_only_when_poll_fresh_and_respects_interval():
    http = _FakeHttp()
    last_poll = 1000.0
    p = HeartbeatPinger(
        "https://hc.example/ping/abc",
        http,
        interval_seconds=300.0,
        max_poll_lag_seconds=300.0,
        last_poll_ok=lambda: last_poll,
    )
    # Первый пинг проходит, когда poll свежий
    assert await p.ping_if_due(now=1050.0) is True
    assert http.calls == ["https://hc.example/ping/abc"]

    # Слишком рано — пропускаем
    assert await p.ping_if_due(now=1200.0) is False
    assert len(http.calls) == 1

    # Пора с небольшим джиттером (290s при интервале 300s)
    last_poll = 1330.0
    assert await p.ping_if_due(now=1340.0) is True
    assert len(http.calls) == 2

    # Если getUpdates завис — НЕ пингуем, чтобы внешний сервис поднял тревогу
    last_poll = 1330.0
    assert await p.ping_if_due(now=1700.0) is False
    assert len(http.calls) == 2


@pytest.mark.asyncio
async def test_heartbeat_swallows_errors_without_crashing():
    http = _FakeHttp(exc=RuntimeError("boom"))
    p = HeartbeatPinger("https://hc.example/secret-token", http, interval_seconds=60.0)
    assert await p.ping_if_due(now=1000.0) is False
    assert len(http.calls) == 1
