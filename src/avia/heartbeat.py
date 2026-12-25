"""Внешний сигнал работоспособности (dead-man's-switch heartbeat).

Раз в `interval_seconds` отправляет лёгкий GET-запрос на `HEALTHCHECK_URL`
(Healthchecks.io, Uptime Kuma push URL или любой свой мониторинг), но ТОЛЬКО если
основной цикл опроса Telegram (`getUpdates`) отвечал не позже чем `max_poll_lag_seconds`
назад. Если бот упал, повис или потерял связь с Telegram, пинги прекратятся и внешний
сервис пришлёт отдельный алерт.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable

log = logging.getLogger("avia.heartbeat")

DEFAULT_INTERVAL_SECONDS = 300.0
DEFAULT_MAX_POLL_LAG_SECONDS = 300.0
LOG_COOLDOWN_SECONDS = 1800.0


class HeartbeatPinger:
    def __init__(
        self,
        url: str,
        http_client: Any,
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        max_poll_lag_seconds: float = DEFAULT_MAX_POLL_LAG_SECONDS,
        last_poll_ok: Callable[[], float] | None = None,
    ) -> None:
        self.url = (url or "").strip()
        self.http = http_client
        self.interval_seconds = max(30.0, float(interval_seconds))
        self.max_poll_lag_seconds = max(60.0, float(max_poll_lag_seconds))
        self.last_poll_ok = last_poll_ok
        self._last_ping_at: float = 0.0
        self._last_err_log_at: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def should_ping(self, now: float | None = None) -> bool:
        if not self.enabled:
            return False
        ts = time.time() if now is None else float(now)
        if self._last_ping_at > 0 and (ts - self._last_ping_at) < max(0.0, self.interval_seconds - 15.0):
            return False
        if self.last_poll_ok is not None:
            poll_ts = float(self.last_poll_ok() or 0.0)
            if poll_ts <= 0 or (ts - poll_ts) > self.max_poll_lag_seconds:
                return False
        return True

    async def ping_if_due(self, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        if not self.should_ping(ts):
            return False
        # Сдвигаем метку до запроса, чтобы при медленной сети не слать дубли
        self._last_ping_at = ts
        try:
            resp = await self.http.get(self.url, timeout=10.0)
            status = getattr(resp, "status_code", 200)
            if 200 <= int(status) < 400:
                return True
            self._log_error(ts, f"status={status}")
            return False
        except Exception as exc:
            self._log_error(ts, type(exc).__name__)
            return False

    def _log_error(self, ts: float, detail: str) -> None:
        if (ts - self._last_err_log_at) >= LOG_COOLDOWN_SECONDS:
            self._last_err_log_at = ts
            # URL может содержать секретный токен мониторинга — в лог его не пишем
            log.warning("heartbeat ping failed (%s)", detail)
