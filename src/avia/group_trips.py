"""Диспетчер бесед. Личные диалоги никогда не получают идентификатор группы."""

from __future__ import annotations

import logging
import re
import time
from html import escape
from typing import TYPE_CHECKING

from . import group_cards
from .clouds.content import dates, route
from .clouds.messages import btn
from .group_delivery import GroupDelivery, Target
from .group_settings import changed_filters, settings_page
from .group_share import Invites
from .group_store import GroupTrip
from .offers import assign_ids, compute_offer_id

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger("avia.groups")
GROUPS = {"group", "supergroup"}
STALE = "Эта кнопка устарела. Откройте список поездок заново."
REFRESH_SECONDS = 300


def _target(msg: dict) -> Target:
    # У ответа на обычное сообщение тоже может быть message_thread_id.
    return msg["chat"]["id"], (msg.get("message_thread_id") or 0) if msg.get("is_topic_message") else 0


def _card_button(trip: GroupTrip, label: str) -> dict:
    # Telegram использует внутренний номер супергруппы в ссылке на сообщение.
    channel = -trip.sub.chat_id - 10**12
    if trip.message_id and channel > 0:
        topic = f"{trip.thread_id}/" if trip.thread_id else ""
        return {"text": label, "url": f"https://t.me/c/{channel}/{topic}{trip.message_id}"}
    return btn(label, f"grp:show:{trip.sub.id}")


class GroupRouter(GroupDelivery):
    def __init__(self, bot: Bot):
        super().__init__(bot)
        self.invites = Invites()
        self._profile: dict = {}
        self._profile_until = 0.0
        self._last: dict[tuple[int, str], float] = {}
        self._checking: set[int] = set()
        self.private_message = bot.handle
        self.private_callback = bot.handle_callback
        self.private_notify = bot._scheduler_notify

    def install(self):
        """Общий вход для обоих вариантов интерфейса и для планировщика."""
        self.bot.handle = self.message
        self.bot.handle_callback = self.callback
        self.bot._scheduler_notify = self
        service = getattr(self.bot, "billing_service", None)
        if service is not None:
            service.on_group_paid = self._refresh_paid_card

    async def _refresh_paid_card(self, sub_id: int) -> None:
        trip = self.store.get(sub_id)
        if trip is not None:
            async with self.lock(trip.sub.chat_id):
                await self.publish(trip)

    async def chat_member(self, event: dict) -> None:
        """Мгновенное снятие поездок, если бота удалили из беседы."""
        chat = event.get("chat") or {}
        if chat.get("type") not in GROUPS or chat.get("id", 0) >= 0:
            return
        new_status = (event.get("new_chat_member") or {}).get("status", "")
        if new_status in ("left", "kicked"):
            async with self.lock(chat["id"]):
                self.store.remove_chat(chat["id"])

    async def __call__(self, chat_id: int, text: str, reply_markup: dict | None) -> None:
        await self.private_notify(chat_id, text, reply_markup)

    async def _me(self) -> dict:
        if time.monotonic() >= self._profile_until:
            profile = await self.bot.call("getMe")
            if not profile.get("username") or not profile.get("id"):
                raise ValueError("Не удалось получить имя бота. Попробуйте позже.")
            self._profile = profile
            self._profile_until = time.monotonic() + (300 if profile.get("can_join_groups") else 0)
        return self._profile

    def _allowed(self, user: dict) -> bool:
        uid = user.get("id")
        if not isinstance(uid, int) or uid <= 0 or user.get("is_bot"):
            return False
        if uid in self.bot.s.tg_allowed_ids:
            return True
        if not self.bot.s.tg_open:
            return False
        rec = self.bot.users.get(uid)
        return rec is None or not rec.blocked

    def _limit(self, key: int, action: str, seconds: int) -> bool:
        now = time.monotonic()
        if self._last.get((key, action), 0) > now:
            return False
        if len(self._last) > 1024:
            self._last = {k: t for k, t in self._last.items() if t > now}
        self._last[key, action] = now + seconds
        return True

    async def message(self, msg: dict):
        chat = msg["chat"]
        user = msg.get("from") or {}
        text = (msg.get("text") or "").strip()
        if chat.get("type", "private") not in GROUPS:
            if chat.get("type") == "private" and chat["id"] == user.get("id") and text == "/start group":
                if await self.bot._new_person_over_limit(user, chat):
                    return await self.bot.send(chat["id"], "Лимит новых пользователей на сегодня исчерпан.")
                if self.bot._admit(user, chat):
                    uid = chat["id"]
                    await self.bot.send(
                        uid,
                        "Найдите билет на всех пассажиров. Откройте его и нажмите "
                        "«Отслеживать в беседе». В группу попадёт только выбранная поездка.",
                    )
                    actions = self.bot.dialog.on_callback(uid, "menu:go")
                    self.bot._save_chat_state(uid)
                    return await self.bot._process_actions(uid, actions)
                return
            return await self.private_message(msg)

        if chat["id"] >= 0:
            return
        target = _target(msg)
        try:
            if msg.get("migrate_to_chat_id") or msg.get("migrate_from_chat_id"):
                old_id = msg.get("migrate_from_chat_id", chat["id"])
                new_id = msg.get("migrate_to_chat_id", chat["id"])
                self.store.migrate(old_id, new_id)
                billing = getattr(self.bot, "billing", None)
                if billing is not None:
                    billing.migrate_chat(old_id, new_id)
                return
            left = msg.get("left_chat_member") or {}
            if left.get("is_bot") and left.get("id") == (await self._me())["id"]:
                async with self.lock(chat["id"]):
                    self.store.remove_chat(chat["id"])
                return
            added = [m["id"] for m in msg.get("new_chat_members", []) if m.get("is_bot")]
            if added and (await self._me())["id"] in added:
                if self.bot.s.tg_open or self._allowed(user):
                    await self._listing(target)
                return
            command = re.fullmatch(r"/(trips|start|trip)(?:@(\w+))?(?:\s+trip_([A-Za-z0-9_-]{20}))?", text)
            if not command or (command[1] == "start" and not command[2] and not command[3]):
                return
            if msg.get("sender_chat") or not self._allowed(user):
                return
            if command[2] and command[2].lower() != (await self._me())["username"].lower():
                return
            if not command[3]:
                return await self._listing(target)
            key = command[3]
            invite = self.invites.lookup(key, user["id"], target)
            invite.target = target
            await self.send(
                target,
                "<b>Опубликовать поездку в этой беседе?</b>\n"
                "Участники увидят выбранный маршрут, даты, число пассажиров, цены и условия. "
                "Подтвердить может только автор запроса.",
                {
                    "inline_keyboard": [
                        [
                            btn("Опубликовать", f"grp:publish:{key}", "success"),
                            btn("Отмена", f"grp:cancel:{key}"),
                        ]
                    ]
                },
            )
        except ValueError as exc:
            if self._limit(chat["id"], "error", 5):
                await self.send(target, escape(str(exc)))
        except Exception:
            log.exception("Не удалось обработать команду беседы %s", chat["id"])

    async def _listing(self, target: Target):
        trips = self.store.list_active(*target)
        today = self.bot.dialog.today()
        rows = []
        for trip in trips:
            if trip.sub.depart >= today:
                q = trip.sub.query()
                name = f"{route(q, short=True)} · {dates(q)} · {q.adults} пасс."
                if trip.sub.flight_filter:
                    name += " · " + trip.sub.flight_filter[:5]
                rows.append([_card_button(trip, name)])
        name = (await self._me())["username"]
        text = "<b>Совместные поездки</b>\n"
        if not rows:
            text += "Я могу следить за ценой на всех пассажиров и сообщать о снижении.\n"
        text += (
            "Выберите билет в личном чате и нажмите «Отслеживать в беседе». "
            "В одной группе можно вести до трёх поездок.\n"
            f"Список поездок — /trips@{name}"
        )
        rows.append(
            [{"text": "Создать поездку", "url": f"https://t.me/{name}?start=group", "style": "success"}]
        )
        await self.send(target, text, {"inline_keyboard": rows})

    async def _answer(self, cq: dict, text: str = "", *, alert: bool = False):
        if not cq.get("id"):
            return
        try:
            await self.bot.call(
                "answerCallbackQuery", callback_query_id=cq["id"], text=text[:195], show_alert=alert
            )
        except Exception:
            log.warning("Не удалось подтвердить нажатие в беседе", exc_info=True)

    async def callback(self, cq: dict):
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        data = cq.get("data") or ""
        user = cq.get("from") or {}
        group = chat.get("type") in GROUPS
        billing_service = getattr(self.bot, "billing_service", None)
        if billing_service is not None and data.startswith(("pay:", "b2b:")):
            if group and chat.get("id", 0) >= 0:
                return
            if data not in ("pay:terms", "pay:support") and not self._allowed(user):
                return await self._answer(cq, "Нет доступа.")
            return await billing_service.handle_callback(cq)
        if not group and not data.startswith("share:"):
            return await self.private_callback(cq)
        if group and (not data.startswith("grp:") or chat.get("id", 0) >= 0):
            return
        if not self._allowed(user):
            return await self._answer(cq, "Нет доступа.")
        uid = user["id"]
        try:
            if not group:
                if chat.get("type") != "private" or chat.get("id") != uid:
                    return await self._answer(cq, "Откройте билет в личном чате.")
                return await self._share(cq, uid, data)
            target = _target(msg)
            if data == "grp:list":
                if not self._limit(target[0], "list", 5):
                    return await self._answer(cq, "Список уже отправлен.")
                await self._answer(cq)
                return await self._listing(target)
            mid = msg["message_id"]
            parts = data.split(":")
            if len(parts) not in (3, 4):
                raise ValueError(STALE)
            action, key = parts[1:3]
            value = parts[3] if len(parts) == 4 else ""
            if action in ("publish", "cancel"):
                async with self.lock(target[0]):
                    return await self._confirm(cq, target, uid, mid, key, action)
            if not re.fullmatch(r"[1-9][0-9]{0,17}", key):
                raise ValueError(STALE)
            sid = int(key)
            if action == "refresh":
                return await self._refresh(cq, self._owned(target, sid))
            async with self.lock(target[0]):
                trip = self._owned(target, sid)
                if action == "buy":
                    bought = uid not in trip.buyers
                    self.store.purchase(sid, uid, user.get("first_name") or "Участник", bought)
                    await self._answer(
                        cq, "Готово! Нажмите ещё раз, чтобы снять отметку." if bought else "Отметка снята."
                    )
                    updated = self._owned(target, sid)
                    await self.publish(updated)
                    if bought and getattr(self.bot, "billing", None) is not None and len(updated.buyers) >= updated.sub.adults:
                        from .billing import all_bought_prompt_text

                        await self.send(
                            target,
                            all_bought_prompt_text(
                                f"{route(updated.sub.query())} · {dates(updated.sub.query())}",
                                len(updated.buyers),
                                updated.sub.adults,
                            ),
                            {
                                "inline_keyboard": [
                                    [
                                        btn("✅ Да, остановить", f"grp:confirmstop:{sid}", "danger"),
                                        btn("Продолжить следить", f"grp:close:{sid}"),
                                    ]
                                ]
                            },
                        )
                    return
                if action in ("ticket", "chart", "show"):
                    if (
                        action == "ticket"
                        and value
                        and (not trip.available or not trip.offer or value != compute_offer_id(trip.offer))
                    ):
                        raise ValueError(
                            "Это предложение изменилось. Откройте актуальный билет в карточке поездки."
                        )
                    if trip.message_id and not self._limit(sid, action, 10 if action == "chart" else 3):
                        return await self._answer(cq, "Уже отправил. Посмотрите последние сообщения.")
                    await self._answer(cq)
                    if action == "chart":
                        return await self.chart(trip)
                    if action == "ticket":
                        text, markup = group_cards.ticket(trip)
                        markup["inline_keyboard"][-1] = [_card_button(trip, "‹ К поездке")]
                        return await self.send(target, text, markup)
                    # Обычная группа без ссылок t.me/c. Переход по цитате ведёт к оригиналу.
                    await self.publish(trip)
                    current = self._owned(target, sid)
                    if current.message_id == trip.message_id:
                        await self.bot.call(
                            "sendMessage",
                            chat_id=target[0],
                            message_thread_id=target[1] or None,
                            reply_parameters={"message_id": current.message_id},
                            text="Нажмите на цитату, чтобы открыть общую карточку поездки.",
                            disable_notification=True,
                        )
                    return
                await self._manage(cq, trip, uid, mid, action, value)
        except ValueError as exc:
            await self._answer(cq, str(exc), alert=True)
        except Exception:
            log.exception("Не удалось обновить поездку чата %s", chat.get("id"))
            await self._answer(cq, "Не удалось выполнить действие. Попробуйте позже.")

    async def _share(self, cq: dict, uid: int, data: str):
        parts = data.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(STALE)
        snap = self.bot.store.get(uid)
        if (
            not snap
            or not snap.result_id
            or snap.result_id != parts[1]
            or snap.query.depart < self.bot.dialog.today()
        ):
            raise ValueError("Поиск устарел. Откройте историю и проверьте цены снова.")
        me = await self._me()
        if me.get("can_join_groups") is False:
            raise ValueError("Боту пока запрещено вступать в группы. Сообщите владельцу бота.")
        page = self.invites.private_menu(
            uid, snap, parts[2] if len(parts) == 3 else "", me["username"], self.trials()
        )
        await self._answer(cq)
        await self.bot.send(uid, *page)

    async def _confirm(self, cq: dict, target: Target, uid: int, mid: int, key: str, action: str):
        invite = self.invites.lookup(key, uid, target)
        if invite.target != target or invite.query.depart < self.bot.dialog.today():
            raise ValueError(STALE)
        if action == "cancel":
            del self.invites.items[key]
            await self._answer(cq)
            return await self.send(target, "Публикация отменена.", mid=mid)
        limit_kw = {}
        billing = getattr(self.bot, "billing", None)
        if billing is not None:
            active_in_chat = [t.sub.id for t in self.store.list_active(target[0], target[1])]
            # Собираем также активные поездки в других темах беседы.
            if target[1]:
                active_in_chat = list({*active_in_chat, *(t.sub.id for t in self.store.list_active(target[0], 0))})
            limit_kw["limit"] = billing.group_limit_for_chat(target[0], active_in_chat, owner_id=uid)
        trip = self.store.create(
            *target,
            uid,
            invite.query,
            invite.baggage,
            invite.criteria,
            invite.flight,
            invite.offer,
            invite.observed,
            **limit_kw,
        )
        del self.invites.items[key]
        await self._answer(cq)
        try:
            await self.publish(trip, mid=mid)
        except Exception:
            self.store.deactivate(trip.sub.id)
            raise

    def _owned(self, target: Target, sid: int) -> GroupTrip:
        trip = self.store.get(sid)
        if (
            not trip
            or (trip.sub.chat_id, trip.thread_id) != target
            or trip.sub.depart < self.bot.dialog.today()
        ):
            raise ValueError(STALE)
        return trip

    async def _manage(self, cq: dict, trip: GroupTrip, uid: int, mid: int, action: str, value: str):
        sub = trip.sub
        target = sub.chat_id, trip.thread_id
        if uid != trip.owner_id:
            admins = await self.bot.call("getChatAdministrators", chat_id=sub.chat_id)
            if not any(
                a["user"]["id"] == uid and a["status"] in ("administrator", "creator") for a in admins
            ):
                raise ValueError("Управлять поездкой могут её создатель и администраторы беседы.")
        if mid == trip.message_id and action != "settings":
            raise ValueError("Сначала откройте настройки.")
        if action == "close":
            await self._answer(cq)
            return await self.send(target, "Настройки закрыты.", mid=mid)
        if action == "confirmstop":
            self.store.deactivate(sub.id)
            await self._answer(cq)
            for msg_id in {mid, trip.message_id} - {None}:
                await self.send(target, "Отслеживание поездки завершено.", mid=msg_id)
            return
        if action in ("mode", "limit", "change", "pct"):
            mode, budget = sub.notification_mode, sub.threshold
            if action == "pct":
                billing = getattr(self.bot, "billing", None)
                if billing is None or value not in ("3", "5", "10"):
                    raise ValueError("Выберите порог: 3%, 5% или 10%.")
                billing.set_alert_min_pct(
                    sub.id, int(value), chat_id=trip.sub.chat_id, owner_id=trip.owner_id
                )
            elif action == "change":
                self.store.update_filters(sub.id, *changed_filters(trip, value))
            else:
                if action == "limit":
                    if not re.fullmatch(r"0|[1-9][0-9]{0,8}", value):
                        raise ValueError("Укажите общий бюджет в рублях.")
                    budget = int(value) or None
                    if mode == "budget" and not budget:
                        mode = "drop"
                else:
                    mode = value
                self.store.update_settings(sub.id, mode, budget)
            trip = self._owned(target, sub.id)
            action, value = "settings", ""
            await self._answer(cq, "Сохранено")
            await self.publish(trip)
        else:
            await self._answer(cq)
        min_pct = None
        billing = getattr(self.bot, "billing", None)
        if billing is not None:
            tier = billing.effective_for_sub(trip.sub.id, trip.sub.chat_id, owner_id=trip.owner_id)
            if tier.allow_price_changes_mode:
                min_pct = billing.alert_min_pct_for_sub(trip.sub.id)
        page = settings_page(trip, action, value, min_pct=min_pct)
        await self.send(target, *page, mid=None if mid == trip.message_id else mid)

    async def _refresh(self, cq: dict, trip: GroupTrip):
        sub = trip.sub
        if sub.id in self._checking:
            raise ValueError("Уже проверяю эту поездку.")
        if time.time() - (sub.last_checked_at or 0) < REFRESH_SECONDS:
            raise ValueError("Недавно проверил цену. Повторить можно через 5 минут после проверки.")
        if self.bot._search_budget_wait(sub.chat_id):
            raise ValueError("Сейчас много запросов. Попробуйте позже.")
        if not self._limit(sub.id, "refresh", REFRESH_SECONDS):
            raise ValueError("Повторная проверка доступна раз в 5 минут.")
        self.bot._note_search_budget(sub.chat_id)
        self._checking.add(sub.id)
        try:
            await self._answer(cq, "Проверяю цену. Обновлю общую карточку.")
            started = time.time()
            try:
                results = await self.bot._scheduler_search(sub.query())
            except Exception:
                log.exception("Не удалась ручная проверка поездки %s", sub.id)
                results = []
            assign_ids(results)
            await self.observe(sub, results, started, manual=True)
        finally:
            self._checking.discard(sub.id)
