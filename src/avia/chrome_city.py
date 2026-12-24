"""Чтение видимых карточек City.Travel через обычные элементы страницы."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeout

from .collector import Snapshot, check_captcha_dom, is_blocked, is_captcha_url

_MORE = re.compile(r"^показать ещ[её]$", re.IGNORECASE)


def desktop_counts(text: str) -> tuple[int, int | None]:
    """Число показанных карточек и заявленный сайтом размер выдачи."""
    text = text.partition("ПОЛЬЗОВАТЕЛЯМ")[0]
    count = r"(\d{1,5}(?:[ \xa0\u202f]\d{3})?)"
    total = (re.search(rf"\bВсе\s+{count}\s+вариант", text, re.IGNORECASE)
             or re.search(rf"\bВсе\s+варианты\s*\(\s*{count}\s*\)", text, re.IGNORECASE))
    return (sum(s.strip() == "Купить" for s in text.splitlines()),
            int("".join(total[1].split())) if total else None)


def same_search(actual: str, expected: str) -> bool:
    # После загрузки City.Travel подставляет идентификатор поиска вместо нулей.
    current, wanted = urlsplit(actual), urlsplit(expected)
    if current[:2] != wanted[:2]:
        return False
    path, _, token = current.path.rstrip("/").rpartition("/")
    return path == wanted.path.rstrip("/").rpartition("/")[0] and bool(
        re.fullmatch(r"[a-zA-Z0-9_-]{16,64}", token)
    )


async def _click(page: Page, label: str | re.Pattern[str]) -> bool:
    for item in await page.get_by_text(label, exact=True).all():
        if await item.is_visible():
            try:
                await item.click(timeout=3000)
            except PlaywrightTimeout:
                # Список перерисовался. Сохраняем видимые карточки с признаком неполноты.
                return False
            return True
    return False


async def read_city(page: Page, url: str, blocked: Callable[[], bool]) -> Snapshot:
    """Выбрать рубли до поиска и раскрыть только доступные на странице карточки."""
    denied = Snapshot(url, "", blocked=True, desktop=True)
    started = time.monotonic()

    async def visible_text() -> str | None:
        if blocked() or is_captcha_url(page.url) or await check_captcha_dom(page):
            return None
        text = await page.inner_text("body", timeout=3000)
        return None if blocked() or is_blocked(text) else text

    await page.goto("https://city.travel/", wait_until="domcontentloaded", timeout=15_000)
    await page.wait_for_timeout(1200)
    text = await visible_text()
    if text is None:
        return denied
    header = text.splitlines()[:12]
    if "RUB" not in header:
        currency = next((s for s in header if re.fullmatch(r"[A-Z]{3}", s)), None)
        if not currency:
            raise ValueError("Не определена валюта City.Travel")
        for label in (currency, "Валюта / Currency", "RUB", "Готово"):
            if await visible_text() is None:
                return denied
            await _click(page, label)
            await page.wait_for_timeout(600)
        await page.wait_for_timeout(1000)
        text = await visible_text()
        if text is None:
            return denied
        if "RUB" not in text.splitlines()[:12]:
            raise ValueError("Не удалось выбрать рубли на City.Travel")

    await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
    # Оставляем запас до JOB_TIMEOUT (55 с), чтобы вернуть уже загруженные карточки, а не таймаут.
    deadline = min(started + 46, time.monotonic() + 16)
    clicked_at = 0
    clicks = 0
    last_text = ""
    while True:
        try:
            text = await visible_text()
        except PlaywrightTimeout:
            if last_text:
                text = last_text
                break
            raise
        if text is None:
            return denied
        # В карточках нет года. Сверяем адрес, включая год и маршрут.
        if not same_search(page.url, url):
            raise ValueError("City.Travel изменил адрес выдачи")
        last_text = text
        shown, total = desktop_counts(text)
        if (shown and shown == total) or time.monotonic() >= deadline:
            break
        if shown > clicked_at:
            if clicks >= 12 or not await _click(page, _MORE):
                try:
                    text = await visible_text()
                except PlaywrightTimeout:
                    text = last_text
                    break
                if text is None:
                    return denied
                if not same_search(page.url, url):
                    raise ValueError("City.Travel изменил адрес выдачи")
                break
            clicks += 1
            clicked_at = shown
        await page.wait_for_timeout(500)
    return denied if blocked() else Snapshot(url, text, desktop=True)
