"""Private Telegram admin workflows."""

import asyncio
import logging
import time
from datetime import date, timedelta
from urllib.parse import urlsplit

from . import admin_panel as ui, pipeline
from .billing import INFINITE_PLUS_DAYS, is_infinite_until
from .models import Query

log = logging.getLogger(__name__)
MAINTENANCE = "🚧 Идут технические работы. Попробуйте позже."


def content(msg):
    if msg.get("photo"):
        return dict(
            photo=msg["photo"][-1]["file_id"],
            caption=msg.get("caption", ""),
            caption_entities=msg.get("caption_entities", []),
        )
    if msg.get("text"):
        return dict(text=msg["text"], entities=msg.get("entities", []))


class AdminService:
    def __init__(self, bot):
        self.bot = bot
        self.users = bot.users
        self.flag = bot.s.storage_dir / "maintenance.flag"
        self.locks = {uid: asyncio.Lock() for uid in bot.s.tg_allowed_ids}
        self.pending = {}
        self.drafts = {}
        self.confirm = {}
        self.job = None

    @property
    def is_maintenance(self):
        return self.flag.exists()

    async def set_commands(self):
        commands = [
            dict(command=k, description=v)
            for k, v in (
                ("start", "Главное меню"),
                ("price", "Поиск билетов"),
                ("history", "История поиска"),
                ("tracking", "Подписки"),
                ("settings", "Настройки"),
                ("help", "Помощь"),
                ("cancel", "Отменить поиск"),
            )
        ]
        for uid in [None, *self.bot.s.tg_allowed_ids]:
            scope = (
                dict(type="default") if uid is None else dict(type="chat", chat_id=uid)
            )
            extra = (
                []
                if uid is None
                else [dict(command="admin", description="Панель администратора")]
            )
            try:
                await self.bot.call(
                    "setMyCommands", scope=scope, commands=commands + extra
                )
            except Exception:
                log.warning("setMyCommands failed for %s", scope, exc_info=True)

    def audiences(self):
        cutoff = time.time() - 604800
        ids = set(self.users.all_active_ids())
        plus = self.bot.billing.active_plus_user_ids() if self.bot.billing else set()
        return dict(
            all=ids,
            free=ids - plus - set(self.bot.s.tg_allowed_ids),
            plus=ids & plus,
            act7=set(self.users.active_since_ids(cutoff)),
            sleep7=set(self.users.sleeping_before_ids(cutoff)),
        )

    def fleet(self):
        phones = self.bot._collect_phones_data()["phones"]
        metrics = self.bot.metrics
        stats = metrics.summary(time.time() - 86400) if metrics else {}
        total = stats.pop("_total", {})
        runs = total.get("runs", 0)
        degraded = []
        for site, row in stats.items():
            pct = round(100 * row["ok"] / max(1, row["runs"]))
            if pct < 80:
                degraded.append(
                    dict(
                        site=site,
                        ok_pct=pct,
                        failed=row.get("failed", 0),
                        captcha=row.get("captcha", 0),
                    )
                )
        return dict(
            phones_total=len(phones),
            phones_online=sum(p.get("online") is True for p in phones),
            site_runs_24h=runs,
            site_ok_pct=round(100 * total["ok"] / runs) if runs else None,
            degraded_sites=degraded,
            errors_24h=runs - total.get("ok", 0),
        )

    def overview(self):
        ctx = self.bot._collect_overview_data()
        ctx.update(
            self.fleet(),
            maintenance=self.is_maintenance,
            plus_active=len(self.bot.billing.active_plus_user_ids())
            if self.bot.billing
            else None,
            fresh_cache_size=len(self.bot.fresh_cache or ()),
            deep_cache_size=len(self.bot.deep_cache),
        )
        return ctx

    async def show(self, uid, mid, text, kb):
        if not await self.bot._edit_card(uid, mid, text, kb):
            return await self.bot.send(uid, text, kb)

    async def handle_pending_message(self, msg):
        uid = msg.get("from", {}).get("id")
        if (
            uid not in self.pending
            or uid not in self.bot.s.tg_allowed_ids
            or msg["chat"]["id"] != uid
        ):
            return False
        mode, arg = self.pending.pop(uid)
        text = msg.get("text", "")
        if text.startswith("/"):
            self.drafts.pop(uid, None)
            return False
        payload = content(msg)
        if mode == "search":
            try:
                user = self.users.find(text)
            except (ValueError, OverflowError):
                user = None
            if user:
                await self.card(uid, None, user.tg_id)
                return True
            error = "Пользователь не найден. Введите ID или @username."
        elif mode == "url":
            label, _, url = text.partition("|")
            label, url = label.strip(), url.strip()
            try:
                parsed = urlsplit(url)
                valid = (
                    parsed.scheme == "https"
                    and parsed.hostname
                    and not any(c.isspace() for c in url)
                )
            except ValueError:
                valid = False
            if valid and 0 < len(label) <= 64:
                self.drafts[uid].update(
                    button_kind="url",
                    button_label=label,
                    button=dict(text=label, url=url),
                )
                await self.options(uid, None)
                return True
            error = ui.build_broadcast_custom_url_prompt()
        elif not payload:
            error = "Отправьте текст или фото."
        elif mode == "dm":
            try:
                await self.deliver(arg, payload)
            except Exception:
                log.warning("DM failed for %s", arg, exc_info=True)
                await self.bot.send(uid, "Не удалось доставить сообщение.")
            else:
                await self.bot.send(uid, "✅ Сообщение доставлено.")
            await self.card(uid, None, arg)
            return True
        else:
            self.drafts[uid] = dict(
                audience=arg, payload=payload, photo_file_id=payload.get("photo")
            )
            await self.options(uid, None)
            return True
        self.pending[uid] = (mode, arg)
        await self.bot.send(
            uid,
            error,
            ui.make_broadcast_cancel_keyboard(
                "adm:crm" if mode == "search" else "adm:home"
            ),
        )
        return True

    async def deliver(self, target, payload, button=None):
        params = dict(payload)
        if button:
            params["reply_markup"] = dict(inline_keyboard=[[button]])
        return await self.bot.call(
            "sendPhoto" if "photo" in payload else "sendMessage",
            chat_id=target,
            **params,
        )

    async def options(self, uid, mid):
        draft = self.drafts[uid]
        draft["recipient_count"] = len(self.audiences()[draft["audience"]])
        await self.show(
            uid,
            mid,
            ui.build_broadcast_options(draft),
            ui.make_broadcast_options_keyboard(
                draft, billing_enabled=self.bot.billing is not None
            ),
        )

    async def broadcast(self, uid, mid, draft):
        targets = draft["targets"]
        total = len(targets)
        bid = self.users.create_broadcast(uid, draft["audience"], total)
        days = draft.get("bonus_plus_days", 0)
        delivered = blocked = errors = granted = 0
        progress = time.monotonic()
        await self.bot._edit_card(
            uid, mid, ui.build_broadcast_progress(0, total, 0, 0, 0), {}
        )
        for i, target in enumerate(targets, 1):
            try:
                result = await self.deliver(
                    target, draft["payload"], draft.get("button")
                )
            except Exception as exc:
                reason = str(exc).lower()
                if "403" in reason or "bot was blocked" in reason:
                    blocked += 1
                    if target not in self.bot.s.tg_allowed_ids:
                        self.users.set_blocked(target, True)
                else:
                    errors += 1
                    log.warning(
                        "Broadcast %s delivery failed for %s",
                        bid,
                        target,
                        exc_info=True,
                    )
            else:
                delivered += 1
                try:
                    self.users.record_broadcast_message(
                        bid, target, result["message_id"]
                    )
                    if days:
                        self.bot.billing.grant_manual(
                            uid, target, "plus", days=days, extend_plus=True
                        )
                        granted += 1
                except Exception:
                    errors += 1
                    log.exception("Broadcast %s bookkeeping failed for %s", bid, target)
            if time.monotonic() - progress >= 2:
                await self.bot._edit_card(
                    uid,
                    mid,
                    ui.build_broadcast_progress(i, total, delivered, blocked, errors),
                    {},
                )
                progress = time.monotonic()
            await asyncio.sleep(0.045)
        self.users.finish_broadcast(bid, delivered, blocked, errors)
        await self.show(
            uid,
            mid,
            ui.build_broadcast_report(
                total,
                delivered,
                blocked,
                errors,
                bonus_granted=granted,
                bonus_days=days,
            ),
            ui.make_broadcast_report_keyboard(bool(delivered)),
        )

    async def revoke(self, uid, mid, bid):
        failures = 0
        messages = self.users.broadcast_messages(bid)
        for target, message_id in messages:
            try:
                await self.bot.call(
                    "deleteMessage", chat_id=target, message_id=message_id
                )
            except Exception as exc:
                if "message to delete not found" not in str(exc).lower():
                    failures += 1
            await asyncio.sleep(0.045)
        if not failures:
            self.users.mark_broadcast_revoked(bid)
        await self.show(
            uid,
            mid,
            f"Удалено {len(messages) - failures} из {len(messages)}. Ошибок: {failures}.",
            ui.make_broadcast_report_keyboard(bool(failures)),
        )

    async def run_job(self, uid, work):
        try:
            await work
        except Exception:
            log.exception("Admin job failed")
            await self.bot.send(uid, "Ошибка обработки рассылки. Проверьте журнал.")

    async def wizard(self, uid, mid, action, confirmation):
        users = self.users
        draft = self.drafts.get(uid)
        last = users.last_revocable_broadcast()
        key, _, value = action.partition(":")
        if action in ("send", "revoke_ok"):
            if confirmation != (action, mid) or (self.job and not self.job.done()):
                await self.bot.send(
                    uid, "Подтверждение устарело или рассылка ещё выполняется."
                )
                return
            if (
                not draft
                or (action == "send" and "targets" not in draft)
                or (action == "revoke_ok" and "bid" not in draft)
            ):
                return
            draft = self.drafts.pop(uid)
            if action == "send":
                if self.audiences()[draft["audience"]] != draft["targets"]:
                    self.drafts[uid] = draft
                    await self.options(uid, mid)
                    return
                work = self.broadcast(uid, mid, draft)
            else:
                work = self.revoke(uid, mid, draft["bid"])
            self.job = asyncio.create_task(self.run_job(uid, work))
            return
        if action == "revoke" and last:
            self.drafts[uid] = dict(bid=last["id"])
            sent = await self.bot.send(
                uid,
                ui.build_broadcast_revoke_confirm(last),
                ui.make_broadcast_revoke_confirm_keyboard(),
            )
            self.confirm[uid] = ("revoke_ok", sent["message_id"])
            return
        if key == "aud" and value in ui.AUDIENCE_LABELS:
            self.drafts.pop(uid, None)
            self.pending[uid] = ("content", value)
            await self.show(
                uid,
                mid,
                ui.build_broadcast_content_prompt(value, len(self.audiences()[value])),
                ui.make_broadcast_cancel_keyboard(),
            )
            return
        if not draft or "payload" not in draft or action in ("", "cancel", "revoke"):
            self.drafts.pop(uid, None)
            counts = {k: len(v) for k, v in self.audiences().items()}
            await self.show(
                uid,
                mid,
                ui.build_broadcast_menu(counts, last),
                ui.make_broadcast_menu_keyboard(counts, last),
            )
            return
        if action == "preview":
            draft["targets"] = self.audiences()[draft["audience"]]
            draft["recipient_count"] = len(draft["targets"])
            await self.deliver(uid, draft["payload"], draft.get("button"))
            sent = await self.bot.send(
                uid,
                ui.build_broadcast_confirm(draft),
                ui.make_broadcast_confirm_keyboard(len(draft["targets"])),
            )
            if self.drafts.get(uid) is draft:
                self.confirm[uid] = ("send", sent["message_id"])
            return
        if action == "btn:url":
            self.pending[uid] = ("url", None)
            await self.show(
                uid,
                mid,
                ui.build_broadcast_custom_url_prompt(),
                ui.make_broadcast_cancel_keyboard("adm:bc:opts"),
            )
            return
        if key == "btn":
            button = {
                "search": dict(text="🔎 Найти билеты", callback_data="menu:go"),
                "plus": dict(text="✨ Подписка Plus", callback_data="pay:menu"),
            }.get(value)
            draft.update(
                button=button, button_kind=value, button_label=button and button["text"]
            )
        if key == "bonus" and value in ("0", "7", "30") and self.bot.billing:
            draft["bonus_plus_days"] = int(value)
        await self.options(uid, mid)

    async def card(self, uid, mid, target):
        user = self.users.get(target)
        if not user:
            await self.bot.send(uid, "Пользователь не найден.")
            return
        ent = (
            self.bot.billing.active_plus_for_user(target) if self.bot.billing else None
        )
        label = "Free"
        if ent:
            label = "Plus · " + ui.format_plus_until(
                ent.valid_until, is_infinite=is_infinite_until(ent.valid_until)
            )
        ctx = dict(
            user=user,
            is_admin=target in self.bot.s.tg_allowed_ids,
            plan_label=label,
            searches_today=user.searches_today(),
            active_subs=self.bot.subs.list_active(target) if self.bot.subs else [],
        )
        await self.show(
            uid,
            mid,
            ui.build_user_card(ctx),
            ui.make_user_card_keyboard(
                target,
                has_plus=bool(ent),
                blocked=user.blocked,
                billing_enabled=self.bot.billing is not None,
            ),
        )

    async def user_action(self, uid, mid, args):
        raw, _, action = args.partition(":")
        if not raw.isdecimal() or len(raw) > 18:
            return
        target = int(raw)
        user = self.users.get(target)
        if not user:
            await self.bot.send(uid, "Пользователь не найден.")
            return
        if action == "dm":
            self.pending[uid] = ("dm", target)
            await self.show(
                uid,
                mid,
                ui.build_dm_prompt(
                    target, user.username or user.first_name or str(target)
                ),
                ui.make_broadcast_cancel_keyboard(f"adm:u:{target}"),
            )
            return
        if action in ("block", "unblock"):
            if action == "block" and target in self.bot.s.tg_allowed_ids:
                await self.bot.send(uid, "Администратора нельзя заблокировать.")
            else:
                self.users.set_blocked(target, action == "block")
        elif action.startswith("plus:") and self.bot.billing:
            value = action.split(":")[-1]
            if value == "off":
                self.bot.billing.revoke_plus(uid, target)
            elif value in ("7", "30", "90", "inf"):
                days = INFINITE_PLUS_DAYS if value == "inf" else int(value)
                try:
                    self.bot.billing.grant_manual(
                        uid, target, "plus", days=days, extend_plus=True
                    )
                except ValueError as exc:
                    await self.bot.send(uid, str(exc))
        await self.card(uid, mid, target)

    async def crm(self, uid, mid, action):
        billing = self.bot.billing
        if action == "search":
            self.pending[uid] = ("search", None)
            await self.show(
                uid,
                mid,
                ui.build_crm_search_prompt(),
                ui.make_broadcast_cancel_keyboard("adm:crm"),
            )
            return
        kind, _, number = action.partition(":")
        page = int(number) if number.isdecimal() and len(number) < 9 else 0
        if kind == "plus" and billing:
            entries, total = billing.list_active_plus(offset=page * 8, limit=8)
            people = [self.users.get(e.scope_id) for e in entries]
            title = "✨ Plus"
        elif kind == "recent":
            people, total = self.users.recent_page(page * 8, 8)
            title = "👥 Последние пользователи"
        elif kind == "top":
            people = self.users.top_searchers(limit=8)
            total = len(people)
            title = "🏆 Топ по поискам"
        else:
            ctx = await asyncio.to_thread(self.bot._collect_users_data)
            count = len(billing.active_plus_user_ids()) if billing else 0
            ctx["plus_active"] = count if billing else None
            await self.show(
                uid,
                mid,
                ui.build_crm_hub(ctx),
                ui.make_crm_hub_keyboard(count, billing_enabled=bool(billing)),
            )
            return
        items = []
        for user in people:
            if user:
                label = (
                    "@" + user.username
                    if user.username
                    else user.first_name or str(user.tg_id)
                )
                items.append(
                    dict(
                        tg_id=user.tg_id,
                        label=label,
                        btn=label,
                        meta=f"поисков {user.total_searches}",
                    )
                )
        await self.show(
            uid,
            mid,
            ui.build_crm_user_list(title, items, page, total),
            ui.make_crm_user_list_keyboard(items, "adm:crm:" + kind, page, total),
        )

    async def test_parsers(self, uid, mid, route):
        origin, dest = route.split(":")
        depart = date.today() + timedelta(days=14)
        await self.show(uid, mid, "⏳ Проверяю сайты…", {})
        start = time.monotonic()
        rows = []
        try:
            results = await pipeline.search(
                Query(origin, dest, depart), self.bot.s, priority=0
            )
            for r in results:
                rows.append(
                    dict(
                        site=r.site,
                        status="partial" if r.partial else ("ok" if r.ok else "err"),
                        elapsed=r.elapsed,
                        offers=len(r.offers),
                        error=r.error,
                        min_price=min((o.price for o in r.offers), default=None),
                    )
                )
        except Exception:
            log.exception("Parser test failed")
            rows.append(dict(site="Поиск", error="Ошибка запуска проверки"))
        await self.show(
            uid,
            mid,
            ui.build_parser_test_result(
                origin,
                dest,
                depart.strftime("%d.%m.%Y"),
                rows,
                time.monotonic() - start,
            ),
            ui.make_parser_test_keyboard(origin, dest),
        )

    async def handle_callback(self, cq, data):
        uid = cq["from"]["id"]
        msg = cq.get("message") or {}
        mid = msg.get("message_id")
        if uid not in self.bot.s.tg_allowed_ids or msg.get("chat", {}).get("id") != uid:
            return True
        if data.startswith("adm:bc"):
            async with self.locks.setdefault(uid, asyncio.Lock()):
                return await self.dispatch(cq, data, uid, mid)
        return await self.dispatch(cq, data, uid, mid)

    async def dispatch(self, cq, data, uid, mid):
        self.pending.pop(uid, None)
        confirmation = self.confirm.pop(uid, None)
        section, _, action = data[4:].partition(":")
        if section != "bc":
            self.drafts.pop(uid, None)
        if section not in ("bc", "crm", "u", "test", "sys", "analytics", "fleet"):
            return False
        if cq.get("id"):
            await self.bot.call("answerCallbackQuery", callback_query_id=cq["id"])
        if section == "bc":
            await self.wizard(uid, mid, action, confirmation)
        elif section == "crm":
            await self.crm(uid, mid, action)
        elif section == "u":
            await self.user_action(uid, mid, action)
        elif section == "test" and action in ("MOW:LED", "MOW:IST"):
            await self.test_parsers(uid, mid, action)
        elif section == "fleet":
            await self.show(
                uid,
                mid,
                ui.build_fleet_hub(await asyncio.to_thread(self.fleet)),
                ui.make_fleet_hub_keyboard(),
            )
        elif section == "analytics":
            ctx = await asyncio.to_thread(self.bot._collect_overview_data)
            if self.bot.history:
                ctx["routes_7d"] = (
                    await asyncio.to_thread(
                        self.bot.history.tickets_overview, days=7, now=time.time()
                    )
                ).get("routes_count", 0)
            await self.show(
                uid, mid, ui.build_analytics_hub(ctx), ui.make_analytics_hub_keyboard()
            )
        elif section == "sys" and action == "errors":
            errors = (
                self.bot.metrics.recent_errors(limit=20, since_ts=time.time() - 86400)
                if self.bot.metrics
                else []
            )
            await self.show(
                uid,
                mid,
                ui.build_recent_errors(errors),
                ui.make_recent_errors_keyboard(),
            )
        elif section == "sys":
            if action == "maint":
                if self.is_maintenance:
                    self.flag.unlink(missing_ok=True)
                else:
                    self.flag.touch()
            elif action == "cache_clear":
                for cache in (self.bot.fresh_cache, self.bot.deep_cache):
                    if cache is not None:
                        cache.clear()
            ctx = await asyncio.to_thread(self.overview)
            await self.show(
                uid,
                mid,
                ui.build_system_hub(ctx),
                ui.make_system_hub_keyboard(self.is_maintenance),
            )
        return True
