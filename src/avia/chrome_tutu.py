"""Страницы Туту в Chromium. Получаем билеты только через видимую сортировку по цене."""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.async_api import Locator, Page

from .collector import (
    MAX_RESULTS_BYTES,
    Snapshot,
    UpstreamUnreachableError,
    check_captcha_dom,
    is_blocked,
    is_captcha_url,
)

MAX_PAGES = 10


def rubles(value: Any) -> int | None:
    """Туту округляет дробную стоимость тарифа вверх до целого рубля."""
    if not isinstance(value, dict) or value.get("currencyCode") != "RUB":
        return None
    amount, fraction = value.get("amount"), value.get("fraction")
    if type(amount) is not int or type(fraction) is not int or min(amount, fraction) <= 0:
        return None
    return (amount + fraction - 1) // fraction


@dataclass
class OffersPage:
    offset: int
    total: int
    minimum: int
    items: dict[str, Any]
    chunk: dict[str, Any]

    @classmethod
    def decode(cls, url: str, body: str) -> OffersPage | None:
        try:
            src = urlsplit(url)
            if (src.scheme != "https" or src.netloc != "offers-api.tutu.ru"
                    or src.path.rstrip("/") != "/avia/offers/v2"):
                return None
            data = json.loads(body)
            chunk = data[0] if isinstance(data, list) and len(data) == 1 else data
            if chunk["sorting"]["selected"] != "cheapest":
                return None
            summary = chunk["summary"]
            minimum = rubles(summary["totalMinPrice"])
            total = summary["offersTotalAmount"]
            offset = chunk["pagination"]["offset"]
            items = chunk["offers"]["actual"]
            if (not minimum or type(total) is not int or type(offset) is not int
                    or type(summary["offersCurrentAmount"]) is not int
                    or not isinstance(items, dict) or not items or offset < 0
                    or offset + len(items) > total or summary["offersCurrentAmount"] != total
                    or rubles(summary["currentMinPrice"]) != minimum):
                return None
            return cls(offset, total, minimum, items, chunk)
        except (ValueError, KeyError, TypeError):
            return None


async def _sort_button(page: Page) -> Locator:
    # В текущей вёрстке у кнопки нет подписи. Это единственный квадратный
    # значок непосредственно слева от «Фильтров», на одной с ними строке.
    buttons = page.locator('div[role="button"]:visible')
    filters = buttons.filter(has_text=re.compile(r"^Фильтры$"))
    if await filters.count() != 1:
        raise ValueError("Не найдена панель фильтров Туту")
    box = await filters.bounding_box(timeout=1_500)
    if not box:
        raise ValueError("Панель фильтров Туту скрыта")
    choices = []
    for item in await buttons.all():
        bounds = await item.bounding_box(timeout=1_000)
        if not bounds:
            continue
        gap = box["x"] - (bounds["x"] + bounds["width"])
        if (0 <= gap <= box["height"] / 2 and abs(bounds["y"] - box["y"]) <= 3
                and abs(bounds["width"] - box["height"]) <= 3
                and abs(bounds["height"] - box["height"]) <= 3 and not (await item.inner_text()).strip()):
            choices.append(item)
    if len(choices) != 1:
        raise ValueError("Не найдена кнопка сортировки Туту")
    return choices[0]


async def read_tutu(
    page: Page, url: str, payloads: list[tuple[str, str]], blocked: Callable[[], bool], settle_ms: int,
) -> Snapshot:
    """Обновить первую страницу обычной сортировкой, затем прокрутить список."""
    denied = Snapshot(url, "", blocked=True, desktop=True)
    target = urlsplit(url)
    started = time.monotonic()
    api_failed = False
    api_seen = False

    def observe_api_failure(req: Any) -> None:
        nonlocal api_failed
        if urlsplit(getattr(req, "url", "")).netloc == "offers-api.tutu.ru":
            api_failed = True

    def observe_api_response(resp: Any) -> None:
        nonlocal api_seen
        if urlsplit(getattr(resp, "url", "")).netloc == "offers-api.tutu.ru":
            api_seen = True

    page.on("requestfailed", observe_api_failure)
    page.on("response", observe_api_response)

    async def allowed() -> bool:
        if blocked() or is_captcha_url(page.url) or await check_captcha_dom(page):
            return False
        text = await page.inner_text("body", timeout=6_000)
        if blocked() or is_blocked(text) or re.search(
            r"доступ ограничен|проверка безопасности|проверяем браузер|подтвердите, что вы человек", text, re.IGNORECASE,
        ):
            return False
        current = urlsplit(page.url)
        params = parse_qs(current.query, keep_blank_values=True)
        if current[:3] != target[:3] or any(
            params.get(k) != v for k, v in parse_qs(target.query, keep_blank_values=True).items()
        ):
            raise ValueError("Туту изменил адрес поиска")
        return True

    await page.goto(url, wait_until="domcontentloaded", timeout=16_000)
    if not await allowed():
        return denied
    # Список рекомендованных обновляется во время поиска. Если сразу прокрутить
    # его, вторая страница может относиться к другому набору предложений.
    deadline = min(started + 25, time.monotonic() + min(settle_ms, 16_000) / 1000)
    while time.monotonic() < deadline:
        if blocked():
            return denied
        await page.wait_for_timeout(250)
    if not await allowed():
        return denied

    try:
        sort = await _sort_button(page)
    except ValueError:
        if api_failed and not api_seen:
            raise UpstreamUnreachableError("API Туту недоступен с сервера сбора")
        raise
    if not await allowed():
        return denied
    await sort.click(timeout=2_000)
    cheapest = page.get_by_text(re.compile(r"^Сначала деш[её]вые$", re.IGNORECASE))
    await cheapest.wait_for(state="visible", timeout=2_000)
    if not await allowed():
        return denied
    if not await page.get_by_text("Сначала рекомендованные", exact=True).is_visible():
        raise ValueError("Не распознано меню сортировки Туту")
    payloads.clear()
    await cheapest.click(timeout=2_000)

    selected: list[tuple[str, str]] = []
    size = index = offset = 0
    next_scroll = 0.0
    deadline = min(started + 46, time.monotonic() + 17)
    while len(selected) < MAX_PAGES and time.monotonic() < deadline:
        if blocked():
            return denied
        if index < len(payloads):
            entry = payloads[index]
            index += 1
            part = OffersPage.decode(*entry)
            if part is None:
                continue
            size += len(entry[1].encode("utf-8"))
            if size > MAX_RESULTS_BYTES or part.offset != offset:
                break
            selected.append(entry)
            offset += len(part.items)
            if offset == part.total:
                break
            continue
        if selected and time.monotonic() >= next_scroll:
            if not await allowed():
                return denied
            await page.mouse.wheel(0, 2600)
            next_scroll = time.monotonic() + 1.2
        await page.wait_for_timeout(250)
    if not await allowed():
        return denied
    return Snapshot(page.url, "", selected, desktop=True)
