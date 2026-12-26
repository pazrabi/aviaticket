"""Связь экранов «За облаками» с актуальной выдачей, диалогом и подписками бота."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from functools import partial
from typing import TYPE_CHECKING

from ..dialog import HOME_CAPTION, Reply, to_reply_markup
from ..group_share import SHARE_LABEL
from ..group_trips import GroupRouter
from ..offers import compute_offer_id
from ..store import SearchSnapshot
from ..subscriptions import Subscription
from .canvas import cover
from .delivery import Delivery
from .messages import (
    BLUE,
    Journey,
    Page,
    board_page,
    btn,
    fill_board,
    is_timetable,
    styled,
    watch_menu,
)
from .preferences import ZONES, View, find_zone, local_clock
from .settings import adjust, settings_page, sky_page, view_page, zones_page
from .tracking import Notice

if TYPE_CHECKING:
    from ..bot import Bot

log = logging.getLogger("avia.clouds")
UI_PREFIXES = ("view:", "sky:", "settings:", "board:", "air:", "note:")
COMMANDS = ("/view", "/sky", "/zone", "/settings")


class CloudUI:
    def __init__(self, bot: Bot):
        self.bot = bot
        self.delivery = Delivery(bot)
        self._locks = [asyncio.Lock() for _ in range(64)]
        self.groups = GroupRouter(bot)
        self.groups.install()

    async def prefs(self, chat: int) -> View:
        try:
            raw = await asyncio.to_thread(self.bot.users.display_settings, chat)
            return View.load(raw)
        except Exception:
            log.exception("Не удалось загрузить вид сообщений")
            return View()

    async def _save(self, chat: int, prefs: View):
        await asyncio.to_thread(self.bot.users.set_display_settings, chat, prefs.dumps())

    def _last(self, chat: int, sid: str) -> SearchSnapshot | None:
        snap = self.bot.store.get(chat)
        return snap if snap and snap.result_id == sid and sid else None

    def _sample_page(self, chat: int, prefs: View, tab: str, index: int = 0) -> Page:
        snap = self.bot.store.get(chat)
        if not snap or not snap.flat:
            return view_page(prefs, tab)
        offers = snap.flat[:5]
        index %= len(offers)
        example = Journey.search(snap, offers[index]).event
        return view_page(prefs, tab, example, index=index, count=len(offers))

    def expired(self, chat: int, sid: str) -> Page:
        reply = self.bot.dialog._expired_reply(sid, self.bot.store.parameters(chat, sid))
        return Page(reply.text, to_reply_markup(reply.keyboard)["inline_keyboard"])

    async def _home(self, chat: int, item: Reply, prefs: View) -> Page:
        rows = styled(to_reply_markup(item.keyboard), prefs)["inline_keyboard"]
        mode = prefs.scene()
        return Page(item.text, rows, partial(cover, mode) if prefs.cover else None, HOME_CAPTION, mode)

    async def board(
        self, chat: int, sid: str, mid: int | None, *, photo: bool = False, pending: int = 0, page: int = 0
    ) -> tuple[bool, object]:
        snap = self._last(chat, sid)
        screen = await self.board_screen(chat, snap, pending=pending, page=page)
        if screen is None:
            return False, None
        return True, await self.delivery.publish(chat, screen, mid, photo)

    async def board_screen(
        self, chat: int, snap: SearchSnapshot | None, *, pending: int, page: int = 0
    ) -> Page | None:
        if not snap or not self.bot.s.cloud_cards or not is_timetable(snap.flat, snap.query):
            return None
        prefs = await self.prefs(chat)
        if not page:
            snap.flat = fill_board(snap)
            snap.initial_count = snap.shown = len(snap.flat)
        return board_page(snap, prefs, page=page, pending=pending)

    async def reply(self, chat: int, item: Reply, mid: int | None, photo: bool) -> bool:
        if item.surface == "ticket" and item.offer and item.result_id:
            share = (SHARE_LABEL, f"share:{item.result_id}:{compute_offer_id(item.offer)}")
            item.keyboard = [*(item.keyboard or []), [share]]
        if not item.surface or not self.bot.s.cloud_cards:
            return False
        if item.surface in {"board", "more"}:
            shown, _ = await self.board(chat, item.result_id, mid, photo=photo, page=item.page)
            return shown
        prefs = await self.prefs(chat)
        if item.surface == "home":
            page = await self._home(chat, item, prefs)
        elif item.surface == "ticket" and item.offer:
            snap = self._last(chat, item.result_id)
            if not snap or snap.view != "compact" or not is_timetable([item.offer], snap.query):
                return False
            page = self._ticket(Journey.search(snap, item.offer), prefs)
        else:
            return False
        await self.delivery.publish(chat, page, mid, photo)
        return True

    @staticmethod
    def _ticket(journey: Journey, view: View) -> Page:
        page = journey.ticket(view)
        if not journey.is_notice:
            page.rows.insert(-1, [btn(SHARE_LABEL, "share:" + journey.prefix.split(":", 1)[1])])
        return page

    async def notify(self, sub: Subscription, notice: Notice) -> None:
        view = await self.prefs(sub.chat_id)
        page = Journey.notification(sub.id, notice).alert(view)
        await self.delivery.publish(sub.chat_id, page)

    async def command(self, chat: int, cmd: str, text: str):
        if cmd == "/zone" and len(text.split(maxsplit=1)) == 2:
            zone = find_zone(text.split(maxsplit=1)[1])
            if zone is None:
                await self.bot.send(
                    chat,
                    "Не нашёл этот часовой пояс. Выберите город в /sky "
                    "или напишите <code>/zone Europe/Moscow</code>.",
                )
                return
            prefs = replace(await self.prefs(chat), zone=zone, cover=True)
            await self._save(chat, prefs)
            await self.delivery.publish(chat, sky_page(prefs))
        else:
            target = {"/view": "view:open", "/settings": "settings:open"}.get(cmd, "sky:open")
            await self.callback(chat, target, None, False)

    async def _settings(self, chat: int, parts: list[str], v: View) -> Page:
        if parts == ["settings", "open"]:
            return settings_page(v)
        if parts == ["view", "open"]:
            return self._sample_page(chat, v, "main")
        if parts == ["view", "cancel"]:
            return Page("Изменения отменены.", [[btn("‹ К настройкам", "settings:open"), btn("В меню", "menu:menu")]])
        if parts[0] == "view" and len(parts) in (4, 5):
            _, code, tab, action, *rest = parts
            index = int(rest[0]) if rest else 0
            draft = v.unpacked(code)
            if action == "save":
                await self._save(chat, draft)
                return Page(
                    "<b>Вид сообщений сохранён</b>\nУведомления · "
                    + ("картинки" if draft.cards else "текст")
                    + "\nТабло и билеты · "
                    + ("картинки" if draft.images else "текст"),
                    [[btn("‹ К настройкам", "settings:open"), btn("В меню", "menu:menu", BLUE)]],
                )
            if action == "next":
                index += 1
            else:
                draft, tab = adjust(draft, tab, action)
            return self._sample_page(chat, draft, tab, index)
        if parts == ["sky", "open"]:
            return sky_page(v)
        if parts == ["sky", "reset"]:
            v = replace(v, zone="", cover=True)
        elif len(parts) == 3 and parts[1] == "page":
            return zones_page(v, int(parts[2]))
        elif len(parts) == 3 and parts[1] == "pick" and 0 <= int(parts[2]) < len(ZONES):
            zone = ZONES[int(parts[2])][1]
            if not local_clock(zone):
                raise ValueError(zone)
            v = replace(v, zone=zone, cover=True)
        else:
            raise ValueError(parts)
        await self._save(chat, v)
        return sky_page(v)

    def _journey(self, chat: int, parts: list[str], v: View) -> Page:
        group, sid, key, *rest = parts
        if group == "note":
            sub = self.bot.dialog._owned_subscription(chat, sid)
            if not sub:
                return Page("Подписка не найдена.", [[btn("Мои маршруты", "menu:track")]])
            notice = Notice.load(sub.query(), self.bot.subs.card(sub.id))
            former = len(rest) == 2 and rest[0] == "old"
            if (
                not notice
                or not notice.key
                or notice.key != key
                or (former and not notice.event.former)
                or sub.depart < self.bot.dialog.today()
            ):
                return Page(
                    "Это уведомление устарело.",
                    [[btn("К подписке", f"sub:{sub.id}"), btn("Искать заново", "menu:go")]],
                )
            journey = Journey.notification(sub.id, notice, former)
        else:
            snap = self._last(chat, sid)
            if not snap:
                return self.expired(chat, sid)
            if group == "board":
                if key == "watch":
                    page = watch_menu(snap, v)
                    page.rows.insert(-1, [btn(SHARE_LABEL, f"share:{sid}")])
                    return page
                if key in ("text", "extra") and snap.flat and snap.view == "compact":
                    return board_page(snap, v, section=key)
                return self.expired(chat, sid)
            offer = next((o for o in snap.pool or snap.flat if compute_offer_id(o) == key), None)
            if offer is None:
                return self.expired(chat, sid)
            journey = Journey.search(snap, offer)
            if rest == ["watch"]:
                page = watch_menu(snap, v, offer)
                page.rows.insert(-1, [btn(SHARE_LABEL, f"share:{sid}:{key}")])
                return page
            if rest == ["choose"]:
                return watch_menu(snap, v, journey.event.former or offer)
        action = rest[-1] if rest else ""
        if action == "ticket":
            return self._ticket(journey, v)
        handlers = {
            "change": journey.compare,
            "via": journey.connection,
            "sites": journey.sellers,
            "details": journey.details,
        }
        if group == "note":
            handlers["alert"] = journey.alert
        if action not in handlers:
            raise ValueError(action)
        return handlers[action](v)

    async def callback(self, chat: int, data: str, mid: int | None, photo: bool) -> None:
        if data == "sky:noop":
            return
        async with self._locks[chat % len(self._locks)]:
            parts = data.split(":")
            prefs = await self.prefs(chat)
            try:
                if parts[0] in ("view", "sky", "settings"):
                    page = await self._settings(chat, parts, prefs)
                else:
                    page = self._journey(chat, parts, prefs)
            except ValueError:
                page = Page("Эта кнопка устарела.", [[btn("В начало", "menu:menu")]])
            await self.delivery.publish(chat, page, mid, photo)
