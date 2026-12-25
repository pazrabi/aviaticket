"""Одна задача Chromium через SSH или выделенный Unix-сокет."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from contextlib import suppress
from dataclasses import replace
from datetime import date
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout

from .collector import Snapshot, UpstreamUnreachableError, fetch_snapshot, is_blocked
from .config import ChromeWorker, SiteConfig, load_sites
from .models import Query
from .sites import build_url

READY = b"aviaticket-chrome/1\n"
MAX_REQUEST = 2048
MAX_REPLY = 12 * 1024 * 1024
JOB_TIMEOUT = 55
READY_TIMEOUT = 8
_JOB_ERRORS = {
    "job_timeout": "Истекло время выполнения задания Chromium",
    "browser_timeout": "Истекло время ожидания страницы Chromium",
    "browser_error": "Ошибка Chromium при загрузке страницы",
    "snapshot_rejected": "Сборщик отклонил полученную страницу",
    "upstream_unreachable": "API сайта недоступен с сервера сбора",
    "page_unexpected": "Страница сборщика не загрузилась в ожидаемом формате",
    "reply_too_large": "Ответ сборщика превысил допустимый размер",
}


class Unavailable(Exception):
    """Соединение не установлено. На этом узле поиск ещё не начался."""


class WorkerError(Exception):
    """Поиск отправлен, результат нельзя использовать."""


def supported(site: SiteConfig, q: Query) -> bool:
    if not site.enabled or site.source != "browser" or not site.parser or site.use_llm:
        return False
    if not all(re.fullmatch(r"[A-Z]{3}", c) for c in (q.origin, q.destination)):
        return False
    if q.origin == q.destination or q.currency != "RUB" or not 1 <= q.adults <= 9:
        return False
    if q.return_date and (not site.url_template_rt or q.return_date < q.depart):
        return False
    return site.parser not in {"city_travel", "ttravel", "tutu"} or q.adults == 1


def _desktop_url(site: SiteConfig, q: Query, extra: dict[str, str] | None) -> str:
    """Компьютерная выдача Т-Путешествий переехала на собственный домен."""
    url = build_url(site, q, extra=extra)
    if site.parser == "ttravel" and url.startswith("https://www.tbank-online.com/travel/flights/"):
        return urlsplit(url)._replace(netloc="t-travel.ru").geturl()
    return url


def _encode(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def _request(site: SiteConfig, q: Query, extra: dict[str, str] | None) -> bytes:
    return _encode({
        "site": site.name, "origin": q.origin, "destination": q.destination,
        "depart": q.depart.isoformat(), "adults": q.adults, "currency": q.currency,
        "return_date": q.return_date.isoformat() if q.return_date else None,
        "extra": extra or {},
    })


def _decode_request(line: bytes, sites: list[SiteConfig], allowed: set[str]) -> tuple[SiteConfig, str]:
    if len(line) > MAX_REQUEST:
        raise ValueError
    job = json.loads(line)
    if not isinstance(job, dict) or set(job) != {
        "site", "origin", "destination", "depart", "adults", "currency", "return_date", "extra"
    }:
        raise ValueError
    name = job.pop("site")
    site = next((s for s in sites if s.name == name and name in allowed), None)
    if not site or type(job["adults"]) is not int:
        raise ValueError
    extra = job.pop("extra")
    keys = {"origin_id", "destination_id", "origin_seo", "destination_seo"}
    if not isinstance(extra, dict) or not set(extra) <= keys or not all(
        isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", v) for v in extra.values()
    ):
        raise ValueError
    job["depart"] = date.fromisoformat(job["depart"])
    if job["return_date"] is not None:
        job["return_date"] = date.fromisoformat(job["return_date"])
    q = Query(**job)
    if not supported(site, q):
        raise ValueError
    return site, _desktop_url(site, q, extra)


def job_timeout(site: SiteConfig) -> int:
    """Адаптивный таймаут серверного Chromium под settle_ms конкретного сайта."""
    settle_sec = int(max(0, getattr(site, "settle_ms", 0) or 0) / 1000)
    return max(JOB_TIMEOUT, settle_sec + 18)


async def _collect(site: SiteConfig, url: str) -> Snapshot:
    # Не сохраняем браузерные профили и не повторяем запросы страницы.
    snap = await asyncio.wait_for(
        fetch_snapshot(url, replace(site, replay_post=None), headless=True, desktop=True),
        timeout=job_timeout(site),
    )
    return checked_snapshot(site, url, snap)


def _payload_url(site: SiteConfig, url: str) -> str:
    # У Ozon парсер узнаёт виджет по типу в query. Полный ID содержит данные сессии.
    clean = url.partition("?")[0].partition("#")[0]
    if site.parser == "ozon_travel":
        src = urlsplit(url)
        if src.scheme == "https" and src.netloc == "www.ozon.ru":
            widgets = parse_qs(src.query, keep_blank_values=True).get("widgetStateId", [])
            if len(widgets) == 1 and re.fullmatch(r"aviaSearchResult(?:-[a-zA-Z0-9_-]+)?", widgets[0]):
                return clean + "?widgetStateId=aviaSearchResult"
    return clean


def checked_snapshot(site: SiteConfig, url: str, snap: Snapshot) -> Snapshot:
    """Одинаковая проверка и очистка выдачи для рабочего и пробного сборщиков."""
    if snap.blocked or is_blocked(snap.text):
        return Snapshot(url, "", blocked=True, desktop=True)
    actual, wanted = urlsplit(snap.url), urlsplit(url)
    params = parse_qs(actual.query, keep_blank_values=True)
    if actual[:3] != wanted[:3] or any(
        params.get(k) != values for k, values in parse_qs(wanted.query, keep_blank_values=True).items()
    ):
        raise WorkerError("Сайт перенаправил сборщик на другую страницу")
    # Не передаём параметры сессии из адресов XHR. Ссылка строится заново на стороне бота.
    payloads = [(_payload_url(site, u), body) for u, body in snap.json_payloads
                if any(marker in u for marker in site.phone_capture_json)]
    return Snapshot(url, snap.text, payloads, desktop=True)


def _decode_reply(line: bytes, url: str) -> Snapshot:
    if not line or len(line) > MAX_REPLY:
        raise WorkerError("Пустой или слишком большой ответ сборщика")
    data = json.loads(line)
    if isinstance(data, dict) and "error" in data:
        # Никогда не включаем текст удалённой ошибки в логи или ответы бота.
        code = data["error"]
        if isinstance(code, str) and code in _JOB_ERRORS:
            raise WorkerError(_JOB_ERRORS[code])
        raise WorkerError("Сборщик не смог обработать запрос")
    if not isinstance(data, dict) or type(data.get("blocked")) is not bool:
        raise WorkerError("Сборщик не смог обработать запрос")
    if data["blocked"]:
        return Snapshot(url, "", blocked=True, desktop=True)
    payloads = data.get("payloads")
    if not isinstance(data.get("text"), str) or not isinstance(payloads, list) or not all(
        isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) for v in p) for p in payloads
    ):
        raise WorkerError("Некорректный ответ сборщика")
    return Snapshot(url, data["text"], [(u, body) for u, body in payloads],
                    blocked=is_blocked(data["text"]), desktop=True)


async def _remote(target: str, request: bytes, url: str, timeout: int = JOB_TIMEOUT) -> Snapshot:
    # Сначала ждём готовности. Если SSH не подключился, можно отдать задачу другому узлу.
    try:
        proc = await asyncio.create_subprocess_exec(
            "ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5",
            "-oForwardAgent=no", "-oClearAllForwardings=yes", "-oSendEnv=-*", target, "avia-chrome-worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=MAX_REPLY,
        )
    except OSError as exc:
        raise Unavailable from exc
    try:
        try:
            if await asyncio.wait_for(proc.stdout.readline(), READY_TIMEOUT) != READY:
                raise Unavailable
        except (asyncio.TimeoutError, OSError, ValueError) as exc:
            raise Unavailable from exc
        proc.stdin.write(request)
        await proc.stdin.drain()
        proc.stdin.close()
        line = await asyncio.wait_for(proc.stdout.readline(), timeout + 5)
        if await asyncio.wait_for(proc.wait(), 3) != 0:
            raise WorkerError("Сборщик завершился с ошибкой")
        return _decode_reply(line, url)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Убрать непрочитанный вывод перед wait, иначе переполненный pipe может удержать процесс.
            await proc.communicate()


async def _via_socket(path: str, request: bytes, url: str, timeout: int = JOB_TIMEOUT) -> Snapshot:
    """По одному соединению на задание. Повтор на другом узле безопасен только до записи."""
    writer = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(path, limit=MAX_REPLY), timeout=2,
            )
            greeting = await asyncio.wait_for(reader.readexactly(len(READY)), READY_TIMEOUT)
            if greeting != READY:
                raise Unavailable
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, OSError) as exc:
            raise Unavailable from exc

        writer.write(request)
        await asyncio.wait_for(writer.drain(), 3)
        # Сборщик читает одну строку и возвращает одну строку с завершающим LF.
        line = await asyncio.wait_for(reader.readline(), timeout + 5)
        if not line.endswith(b"\n"):
            raise WorkerError("Сборщик не закончил ответ")
        return _decode_reply(line, url)
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)


async def collect(worker: ChromeWorker, site: SiteConfig, q: Query, extra: dict[str, str] | None) -> Snapshot:
    if site.name not in worker.sites or not supported(site, q):
        raise WorkerError("Сборщик не поддерживает этот запрос")
    url = _desktop_url(site, q, extra)
    try:
        if worker.target == "local":
            return await _collect(site, url)
        request = _request(site, q, extra)
        timeout = job_timeout(site)
        if worker.socket_path:
            if timeout != JOB_TIMEOUT:
                return await _via_socket(worker.socket_path, request, url, timeout=timeout)
            return await _via_socket(worker.socket_path, request, url)
        if timeout != JOB_TIMEOUT:
            return await _remote(worker.target, request, url, timeout=timeout)
        return await _remote(worker.target, request, url)
    except (Unavailable, WorkerError):
        raise
    except asyncio.TimeoutError as exc:
        raise WorkerError("Истекло время ожидания сборщика") from exc
    except BrowserTimeout as exc:
        raise WorkerError(_JOB_ERRORS["browser_timeout"]) from exc
    except BrowserError as exc:
        raise WorkerError(_JOB_ERRORS["browser_error"]) from exc
    except UpstreamUnreachableError as exc:
        raise WorkerError(_JOB_ERRORS["upstream_unreachable"]) from exc
    except ValueError as exc:
        raise WorkerError(_JOB_ERRORS["page_unexpected"]) from exc
    except Exception as exc:
        raise WorkerError("Сбой серверного браузера") from exc


def _job_reply(site: SiteConfig, url: str) -> bytes:
    """По каналу сборщика передаём только известный код отказа без текста исключения."""
    try:
        snap = asyncio.run(_collect(site, url))
        reply = _encode({"blocked": snap.blocked, "text": snap.text, "payloads": snap.json_payloads})
        if len(reply) > MAX_REPLY:
            return _encode({"error": "reply_too_large"})
        return reply
    except asyncio.TimeoutError:
        return _encode({"error": "job_timeout"})
    except BrowserTimeout:
        return _encode({"error": "browser_timeout"})
    except BrowserError:
        return _encode({"error": "browser_error"})
    except WorkerError:
        return _encode({"error": "snapshot_rejected"})
    except UpstreamUnreachableError:
        return _encode({"error": "upstream_unreachable"})
    except ValueError:
        return _encode({"error": "page_unexpected"})


def main() -> None:
    allowed = {s.strip() for s in os.getenv("AVIA_WORKER_SITES", "").split(",") if s.strip()}
    if not allowed:
        raise SystemExit("AVIA_WORKER_SITES is empty")
    sites = load_sites()
    sys.stdout.buffer.write(READY)
    sys.stdout.buffer.flush()
    try:
        site, url = _decode_request(sys.stdin.buffer.readline(MAX_REQUEST + 1), sites, allowed)
        reply = _job_reply(site, url)
    except Exception:  # noqa: BLE001 — по SSH не отправляем текст исключения и данные страницы
        reply = _encode({"error": "job_failed"})
    sys.stdout.buffer.write(reply)


if __name__ == "__main__":
    main()
