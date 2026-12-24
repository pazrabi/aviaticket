"""Разовый замер выдачи в Chromium. Не читает .env, не использует БД или телефоны.

PYTHONPATH=src python -m avia.chrome_trials --date 2027-02-16 --case 1 --site kupibilet
На один запуск приходится один поиск. Результат в stdout содержит только сводные поля.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import Response
from playwright.async_api import TimeoutError as BrowserTimeout

from .chrome_worker import JOB_TIMEOUT, WorkerError, checked_snapshot
from .collector import (
    DesktopTrace,
    Snapshot,
    fetch_snapshot,
    is_blocked,
    is_captcha_url,
)
from .config import SiteConfig, load_sites
from .models import Offer, Query
from .parsers import PARSERS, aviasales, kupibilet, ozon_travel, yandex_travel
from .sites import build_url

SOURCES = {
    "aviasales": ("www.aviasales.ru", aviasales.results_complete),
    "kupibilet": ("www.kupibilet.ru", kupibilet.results_complete),
    "yandex_travel": ("travel.yandex.ru", yandex_travel.results_complete),
    "ozon_travel": ("www.ozon.ru", ozon_travel.results_complete),
}
# Статические города из yandex_ids. На узлах Chromium нет клиента подсказок.
CITY_IDS = {"MOW": "c213", "LED": "c2", "KUF": "c51", "AER": "c239"}
CASES = (
    ("MOW", "KUF", 0, None),
    ("MOW", "LED", 3, None),
    ("LED", "MOW", 6, 10),
    ("MOW", "AER", 13, None),
    ("MOW", "KUF", 17, 21),
)


def request_for(name: str, first_date: date, case: int) -> tuple[SiteConfig, Query, str]:
    if name not in SOURCES or not 1 <= case <= len(CASES):
        raise ValueError("Неизвестный сценарий")
    origin, destination, there, back = CASES[case - 1]
    q = Query(origin, destination, first_date + timedelta(days=there),
              return_date=first_date + timedelta(days=back) if back is not None else None)
    site = next(s for s in load_sites() if s.name == name)
    if not site.enabled or site.parser != name or site.source != "browser" or site.use_llm:
        raise ValueError("Источник не допущен к проверке")
    extra = {}
    if name == "yandex_travel":
        extra = {"origin_id": CITY_IDS[origin], "destination_id": CITY_IDS[destination]}
    url = build_url(site, q, extra)
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != SOURCES[name][0]:
        raise ValueError("Неожиданный адрес источника")
    return replace(site, replay_post=None), q, url


def retry_until(value: str, now: int) -> int | None:
    """Время следующего разрешённого запроса по Retry-After, в секундах UTC."""
    value = value.strip()
    if not value:
        return None
    try:
        if value.isascii() and value.isdecimal():
            return now + int(value)
        t = parsedate_to_datetime(value)
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return int(t.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return None


@dataclass
class Observation:
    document: int | None = None
    denial: int | None = None
    resource: str | None = None
    captcha: bool = False
    result_responses: int = 0
    resume_at: int | None = None

    def observe(self, response: Response, site: SiteConfig) -> None:
        # Никаких адресов, заголовков, идентификаторов сессий или текстов ответа в отчёте.
        nav = response.request.is_navigation_request()
        result = any(marker in response.url for marker in site.phone_capture_json)
        origin = urlsplit(response.url).hostname == SOURCES[site.name][0]
        if nav and origin:
            try:
                if response.frame.parent_frame is None:
                    self.document = response.status
            except BrowserError:
                # У уже закрытого фрейма не всегда можно прочесть родителя.
                pass
        if result:
            self.result_responses += 1
        if is_captcha_url(response.url):
            self.captcha = True
        if (nav or origin or result) and response.status >= 400:
            until = retry_until(response.headers.get("retry-after", ""), int(time.time()) + 1)
            if until and (self.resume_at is None or until > self.resume_at):
                self.resume_at = until
            if response.status in (401, 403, 429) and not self.denial:
                self.denial = response.status
                self.resource = "document" if nav else "results" if result else "resource"

    def restriction(self) -> str | None:
        if self.denial:
            return f"http_{self.denial}"
        if self.captcha:
            return "captcha"
        return None


def valid_offer(o: Offer, site: str, q: Query) -> bool:
    if o.site != site or type(o.price) is not int or o.price <= 0 or o.currency != "RUB":
        return False

    def matches(value: str | None, expected: date) -> bool:
        try:
            return bool(
                isinstance(value, str) and len(value) >= 16 and value[10] in ("T", " ")
                and datetime.fromisoformat(value).date() == expected
            )
        except (ValueError, TypeError):
            return False

    if not matches(o.depart_at, q.depart):
        return False
    if q.return_date:
        return bool(o.back and matches(o.back.depart_at, q.return_date))
    return o.back is None


def assess(site: SiteConfig, q: Query, url: str, snap: Snapshot) -> dict:
    if snap.blocked or is_captcha_url(snap.url) or is_blocked(snap.text):
        return {"outcome": "restricted"}
    text = snap.text.lower()
    if any(token in text for token in (
        "доступ ограничен", "проверка безопасности", "подтвердите, что вы человек", "проверяем браузер",
    )):
        return {"outcome": "restricted"}
    try:
        snap = checked_snapshot(site, url, snap)
    except WorkerError:
        return {"outcome": "redirect"}
    offers = PARSERS[site.parser](snap, q)
    valid = [o for o in offers if valid_offer(o, site.name, q)]
    complete = SOURCES[site.name][1](snap)
    if not offers:
        outcome = "no_offers" if snap.json_payloads else "no_results"
    elif not valid:
        outcome = "invalid"
    elif not complete or len(valid) != len(offers) or getattr(offers, "skipped", 0):
        outcome = "partial"
    else:
        outcome = "complete"
    return {
        "outcome": outcome, "parsed": len(offers), "valid": len(valid), "chunks": len(snap.json_payloads),
        "minimum": min((o.price for o in valid), default=None), "skipped": getattr(offers, "skipped", 0),
    }


async def trial(site: SiteConfig, q: Query, url: str) -> dict:
    obs = Observation()
    trace = DesktopTrace(lambda resp: obs.observe(resp, site))
    start = time.monotonic()
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        snap = await asyncio.wait_for(
            fetch_snapshot(url, site, headless=True, desktop=True, trace=trace),
            timeout=JOB_TIMEOUT,
        )
        if obs.restriction():
            result = {"outcome": obs.restriction()}
        elif obs.document and obs.document >= 400:
            result = {"outcome": f"http_{obs.document}"}
        else:
            result = assess(site, q, url, snap)
            if result["outcome"] == "restricted" and not trace.signal:
                trace.signal = "page"
    except (asyncio.TimeoutError, BrowserTimeout):
        result = {"outcome": obs.restriction() or ("restricted" if trace.signal else "timeout")}
    except BrowserError as exc:
        # Исключение Playwright может содержать URL и заголовки.
        error = next((v for v in ("ERR_NAME_NOT_RESOLVED", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
                                  "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT", "ERR_CERT_AUTHORITY_INVALID")
                      if v in str(exc)), "browser_error")
        result = {"outcome": obs.restriction() or error}
    except (ValueError, KeyError, TypeError, IndexError, OSError, RuntimeError) as exc:
        result = {"outcome": obs.restriction() or "error", "kind": type(exc).__name__}
    signal = "http" if obs.denial else "captcha_url" if obs.captcha else trace.signal
    return dict(site=site.name, utc=stamp, seconds=round(time.monotonic() - start, 2),
                document=obs.document, denied_resource=obs.resource, captcha=obs.captcha,
                result_responses=obs.result_responses, phase=trace.phase, signal=signal,
                dom_evidence=trace.dom_evidence, resume_at=obs.resume_at, **result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--case", type=int, choices=range(1, len(CASES) + 1), required=True)
    parser.add_argument("--site", choices=tuple(SOURCES), required=True)
    parser.add_argument("--check", action="store_true", help="Проверить сборку запроса без обращения к сайту")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.environ["OFFER_DATE_FROM_PAGE"] = "1"
    site, q, url = request_for(args.site, args.date, args.case)
    if args.check:
        result = {"site": site.name, "outcome": "ready"}
    else:
        if q.depart <= datetime.now(timezone.utc).date():
            parser.error("Нужна будущая дата")
        result = asyncio.run(trial(site, q, url))
    print(json.dumps({"case": args.case, **result}), flush=True)


if __name__ == "__main__":
    main()
