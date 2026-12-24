"""Доставка общей карточки, группового графика и уведомлений в исходную тему."""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from html import escape
from typing import TYPE_CHECKING

from . import charts, group_cards
from .clouds.content import dates, route
from .clouds.messages import btn
from .clouds.tracking import flight_filter
from .filters import apply_criteria
from .formatting import money
from .group_store import GroupStore, GroupTrip
from .models import SiteResult
from .offers import compute_offer_id, filter_by_baggage
from .subscriptions import Subscription

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("avia.groups")
Target = tuple[int, int]


class GroupDelivery:
    def __init__(self, bot: Bot):
        self.bot = bot
        self._store: GroupStore | None = None
        self._locks = [asyncio.Lock() for _ in range(64)]

    @property
    def store(self) -> GroupStore:
        if self._store is None:
            self._store = GroupStore(self.bot.subs)
        return self._store

    def lock(self, chat: int) -> asyncio.Lock:
        return self._locks[chat % len(self._locks)]

    def trials(self) -> set[str]:
        if not self.bot.s.trial_stage:
            return set()
        return {s.name for s in self.bot.s.sites if getattr(s, "stage", "") == "trial"}

    async def send(
        self,
        target: Target,
        text: str,
        markup: dict | None = None,
        *,
        mid: int | None = None,
        quiet: bool = True,
    ) -> int:
        chat, thread = target
        args = {
            "chat_id": chat,
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": markup or {"inline_keyboard": []},
        }
        if mid:
            try:
                await self.bot.call("editMessageText", message_id=mid, **args)
                return mid
            except RuntimeError as err:
                description = str(err).lower()
                if "not modified" in description:
                    return mid
                if (
                    "message to edit not found" not in description
                    and "message can't be edited" not in description
                ):
                    raise
        result = await self.bot.call(
            "sendMessage", **args, message_thread_id=thread or None, disable_notification=quiet
        )
        return result["message_id"]

    async def publish(self, trip: GroupTrip, *, mid: int | None = None) -> None:
        target = trip.sub.chat_id, trip.thread_id
        badge = None
        show_upsell = False
        billing = getattr(self.bot, "billing", None)
        if billing is not None:
            tier = billing.effective_for_sub(trip.sub.id, trip.sub.chat_id, owner_id=trip.owner_id)
            if tier.name in ("b2b_start", "b2b_pro"):
                badge = f"🏷 {tier.branding_text}" if tier.branding_text else "🏷 B2B"
            elif tier.name == "plus":
                badge = "✨ Aviaticket Plus"
            elif tier.name == "trip_group":
                badge = "✨ Про-режим · Trip Pass"
            else:
                show_upsell = True
        message_id = await self.send(
            target,
            *group_cards.card(trip, badge=badge, show_upsell=show_upsell),
            mid=trip.message_id or mid,
        )
        if message_id != trip.message_id:
            self.store.set_message(trip.sub.id, message_id)

    async def chart(self, trip: GroupTrip) -> None:
        sub = trip.sub
        target = sub.chat_id, trip.thread_id
        prices = await asyncio.to_thread(self.bot.subs.price_series, sub.id, time.time() - 30 * 86400)
        q = sub.query()
        title = f"{route(q)}, {dates(q)} · {q.adults} пасс."
        text = f"<b>История цен</b> · {escape(title)}\n"
        text += "Выбранный рейс" if sub.flight_filter else "Весь маршрут"
        text += " · по условиям поездки за последние 30 дней"
        if prices:
            text += f"\nПоследняя цена {money(prices[-1][1], q.currency)} · минимум {money(min(p for _, p in prices), q.currency)}"
        if len(prices) >= 2:
            try:
                png = await asyncio.to_thread(
                    charts.render_price_chart,
                    prices,
                    statistics.median(p for _, p in prices),
                    title,
                    prices[-1][1],
                )
                if png:
                    await self.bot.call(
                        "sendPhoto",
                        chat_id=target[0],
                        message_thread_id=target[1] or None,
                        files={"photo": ("chart.png", png, "image/png")},
                        caption=text,
                        parse_mode="HTML",
                        disable_notification=True,
                    )
                    return
            except (RuntimeError, ValueError, OSError) as err:
                if "403" in str(err) or "429" in str(err):
                    raise
                log.warning("Не удалось отправить график в беседу, показываем цены текстом")
        else:
            text += "\nГрафик появится после второго замера."
        await self.send(target, text)

    async def observe(
        self, sub: Subscription, results: list[SiteResult], started: float, *, manual: bool = False
    ) -> bool:
        """Общий путь фоновой и ручной проверки. Условия могли измениться, пока искали."""
        async with self.lock(sub.chat_id):
            trip = self.store.get(sub.id)
            if (
                not trip
                or trip.sub.chat_id != sub.chat_id
                or trip.sub.depart < self.bot.dialog.today()
                or trip.sub.last_checked_at != sub.last_checked_at
                or trip.sub.criteria != sub.criteria
                or trip.sub.baggage_mode != sub.baggage_mode
                or (trip.sub.last_checked_at or 0) > started
            ):
                return False
            sub = trip.sub
            trials = self.trials()
            live = [r for r in results if r.ok and r.site not in trials and not r.cached]
            if not live:
                # Не позволяем недоступным маршрутам монополизировать очередь.
                if results:
                    self.bot.subs.mark_checked(sub.id, time.time())
                    billing = getattr(self.bot, "billing", None)
                    if billing is not None:
                        billing.record_check_result(sub.id, False, time.time())
                if manual:
                    await self.unavailable(trip)
                return False
            filtered, _ = apply_criteria(live, sub.criteria)
            filtered, _ = filter_by_baggage(filtered, sub.baggage_mode)
            offers = [
                o
                for r in filtered
                for o in r.offers
                if o.price > 0
                and o.currency == "RUB"
                and bool(o.back) == bool(sub.return_date)
                and (not sub.flight_filter or flight_filter(o) == sub.flight_filter)
            ]
            best = min(offers, key=lambda o: o.price, default=None)
            now = time.time()
            min_pct = 3
            billing = getattr(self.bot, "billing", None)
            if billing is not None:
                billing.record_check_result(sub.id, best is not None, now)
                min_pct = billing.alert_min_pct_for_sub(sub.id, now)
            note = group_cards.alert(trip, best, min_pct=min_pct) if best else None
            baseline = group_cards.next_baseline(trip, best, min_pct=min_pct) if best else trip.baseline
            # Не потерять уведомление при временном отказе Telegram.
            self.store.observe(sub.id, best, now, trip.baseline if note else baseline)
            current = self.store.get(sub.id)
            if not current:
                return False
            try:
                await self.publish(current)
                if note:
                    markup = {
                        "inline_keyboard": [
                            [
                                btn("Билет", f"grp:ticket:{sub.id}:{compute_offer_id(best)}"),
                                btn("История цен", f"grp:chart:{sub.id}"),
                            ]
                        ]
                    }
                    await self.send((sub.chat_id, trip.thread_id), note, markup, quiet=False)
                    self.store.set_baseline(sub.id, baseline)
                    self.bot.subs.record_notification(
                        sub.id, best.offer_id, best.price, [note.splitlines()[0]], now
                    )
                    return True
            except RuntimeError as err:
                error = str(err).lower()
                if any(
                    message in error
                    for message in (
                        "bot was kicked",
                        "bot is not a member",
                        "chat not found",
                        "group chat was deleted",
                    )
                ):
                    self.store.remove_chat(sub.chat_id)
                elif "message thread not found" in error:
                    self.store.deactivate(sub.id)
                else:
                    raise
            return False

    async def unavailable(self, trip: GroupTrip) -> None:
        await self.send(
            (trip.sub.chat_id, trip.thread_id),
            group_cards.trip_title(trip.sub.query())
            + "\nНе удалось подтвердить цену. В карточке остался предыдущий замер.",
        )
