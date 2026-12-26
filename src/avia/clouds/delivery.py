"""Доставка карточек через Bot API. Динамические цены не попадают в кэш обложек."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import httpx

from .messages import Page

if TYPE_CHECKING:
    from ..bot import Bot

log = logging.getLogger("avia.clouds")


class Delivery:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.covers: dict[str, str] = {}
        self.render_slots = asyncio.Semaphore(2)

    async def _photo(self, chat: int, page: Page, mid: int | None, *, retries: int | None = None):
        key = page.cover_key
        cached = self.covers.get(key)
        for attempt in range(2 if cached else 1):
            params = {"chat_id": chat, "reply_markup": page.markup}
            caption = {"caption": page.caption, "parse_mode": "HTML"} if page.caption else {}
            if not cached:
                async with self.render_slots:
                    image = await asyncio.to_thread(page.render)
                params["files"] = {"photo": ("aviaticket.jpg", image, "image/jpeg")}
            if mid is not None:
                method = "editMessageMedia"
                params.update(
                    message_id=mid, media={"type": "photo", "media": cached or "attach://photo", **caption}
                )
            else:
                method = "sendPhoto"
                params.update(caption)
                if cached:
                    params["photo"] = cached
            try:
                result = await self.bot.call(method, retries=retries, **params)
            except RuntimeError as err:
                description = str(err).lower()
                if "not modified" in description:
                    return {"message_id": mid}
                if cached and "400" in description and attempt == 0:
                    self.covers.pop(key, None)
                    cached = None
                    continue
                raise
            if key and isinstance(result, dict) and result.get("photo"):
                file_id = result["photo"][-1].get("file_id")
                if file_id:
                    self.covers[key] = file_id
            return result

    async def edit_board(self, chat: int, page: Page, mid: int, photo: bool) -> bool:
        """Промежуточная цена. Только правка на месте, без досылки и ожидания повторов."""
        if not photo:
            return await self.bot._edit_card(chat, mid, page.text, page.markup)
        if not page.render:
            return False
        await self._photo(chat, page, mid, retries=0)
        return True

    async def publish(self, chat: int, page: Page, mid: int | None = None, photo: bool = False):
        """Фото→фото и текст→фото можно править на месте. Фото→текст отправляем отдельно."""
        if page.render and self.bot.s.cloud_cards:
            try:
                return await self._photo(chat, page, mid)
            except (httpx.ReadTimeout, httpx.WriteTimeout):
                # При обрыве после загрузки Telegram мог принять фото. Не дублируем уведомление.
                raise
            except Exception as exc:
                if isinstance(exc, RuntimeError) and ("429" in str(exc) or "403" in str(exc)):
                    raise
                log.warning("Карточка недоступна (%s), использую текст", type(exc).__name__)
        if mid is not None and not photo and len(page.text) <= 4000:
            try:
                return await self.bot.call(
                    "editMessageText",
                    chat_id=chat,
                    message_id=mid,
                    text=page.text,
                    parse_mode="HTML",
                    reply_markup=page.markup,
                )
            except RuntimeError as exc:
                if "not modified" in str(exc).lower():
                    return {"message_id": mid}
                if "429" in str(exc) or "403" in str(exc):
                    raise
        return await self.bot.send(chat, page.text, reply_markup=page.markup)
