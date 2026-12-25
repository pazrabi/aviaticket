from __future__ import annotations

import asyncio
from datetime import date, datetime
from html import escape
import logging
import re
import time
from typing import Any, Callable

from . import advice
from .clouds.content import Change
from .clouds.tracking import Notice, flight_filter, make_notice
from .config import Settings
from .filters import apply_criteria
from .formatting import date_ru, money, site_label
from .history import CACHED_PRICE_SITES, PriceHistory, matches_forecast_trip
from .history_forecast import checked_forecasts
from .models import Offer, Query, SiteResult
from .offers import assign_ids, filter_by_baggage
from .parsing import city_name
from .subscriptions import NotifyRules, Subscription, SubscriptionStore, evaluate
from .tg_text import TG_LIMIT, split_html

log = logging.getLogger("avia.scheduler")


def build_notification(
    sub: Subscription,
    offer: Offer,
    reasons: list[str],
    now: float | None = None,
    extra_lines: list[str] | None = None,
) -> str:
    """Формирует HTML-текст уведомления об изменении цены по подписке."""
    change = next((reason for reason in reasons if reason.startswith(("подорожала", "упала", "подешевела"))), None)
    if change and change.startswith("подорожала"):
        headline, icon = "Цена выросла", "📈"
    elif change:
        headline, icon = "Цена снизилась", "📉"
    elif "новый минимум" in reasons:
        headline, icon = "Новый минимум цены", "📉"
    elif any(reason.startswith("ниже вашего порога") for reason in reasons):
        headline, icon = "Цена в пределах бюджета", "🎯"
    elif typical := next((re.fullmatch(r"на (\d+)% ниже обычного", reason) for reason in reasons
                          if reason.endswith("ниже обычного")), None):
        headline, icon = f"Цена на {typical[1]}% ниже обычной", "💡"
    else:
        headline, icon = "Обновление цены", "🔔"
    if change and (amount := re.fullmatch(r"\S+ на (\d+) ₽(?: \((\d+)%\))?", change)):
        headline += f" на {money(int(amount[1]), 'RUB')}"
        if amount[2]:
            sign = "+" if icon == "📈" else "−"
            headline += f" ({sign}{amount[2]}%)"
    dates = date_ru(sub.depart) + (f" – {date_ru(sub.return_date)}" if sub.return_date else "")
    route = f"{escape(city_name(sub.origin))} → {escape(city_name(sub.destination))}"
    trip = "туда и обратно" if sub.return_date else "в одну сторону"
    lines = [
        f"{icon} <b>{headline}</b>",
        f"<b>{money(offer.price, offer.currency)}</b> · {route}",
        f"{dates} · {trip} · {sub.adults} пасс.",
    ]
    conditions = list(sub.criteria.describe())
    if offer.baggage:
        conditions.insert(0, offer.baggage)
    if conditions:
        lines.append(escape(" · ".join(conditions)))
    if change and sub.last_notified_offer_id and offer.offer_id and sub.last_notified_offer_id != offer.offer_id:
        lines.append("Самый дешёвый вариант изменился")
    if sub.threshold is not None and offer.price <= sub.threshold:
        lines.append(f"Бюджет до {money(sub.threshold, offer.currency)}")
    if extra_lines:
        lines.append("")
        lines.extend(extra_lines)

    text = "\n".join(lines)
    if len(text) > TG_LIMIT:
        # обрезка по символам могла разрезать тег, и Telegram отверг бы уведомление целиком
        text = split_html(text, TG_LIMIT)[0]
    return text


def build_notification_markup(sub: Subscription, offer: Offer | None = None) -> dict[str, Any]:
    """Формирует инлайн-клавиатуру к уведомлению о цене."""
    rows = []
    if offer is not None and offer.url and offer.url.startswith(("https://", "http://")):
        label = "К билету" if offer.url_is_direct else f"Результаты · {site_label(offer.site)}"
        rows.append([{"text": label, "url": offer.url}])
    rows.append([
        {"text": "История цен", "callback_data": f"hist:sub:{sub.id}"},
        {"text": "Настройки", "callback_data": f"sub:{sub.id}"},
    ])
    return {"inline_keyboard": rows}


class Scheduler:
    def __init__(
        self,
        store: SubscriptionStore,
        search_fn: Callable[[Query], Any],
        notify_fn: Callable[[int, str, dict[str, Any] | None], Any],
        history: PriceHistory | None = None,
        rules: NotifyRules | None = None,
        clock: Callable[[], float] = time.time,
        today: Callable[[], date] = date.today,
        max_groups_per_run: int = 5,
        trial_sites: set[str] = frozenset(),
        prefilter: Any | None = None,
        notify_card: Callable[[Subscription, Notice], Any] | None = None,
        billing: Any | None = None,
        forecast_settings: Settings | None = None,
    ) -> None:
        self.store = store
        self.search_fn = search_fn
        self.notify_fn = notify_fn
        # У диспетчера бесед есть отдельный обработчик каждого замера, включая тихие.
        self.group_check = getattr(notify_fn, "observe", None)
        self.notify_card = notify_card
        self.history = history
        self.forecast_settings = forecast_settings
        self.rules = rules if rules is not None else NotifyRules()
        self.clock = clock
        self.today = today
        self.max_groups_per_run = max_groups_per_run
        # КТ4, работа 2: предфильтр подписок (sub_prefilter.SubPrefilter); None — собираем каждую проверку, как было
        self.prefilter = prefilter
        self.billing = billing
        try:
            self.trial_sites = set(trial_sites) if trial_sites else frozenset()
        except Exception as e:
            log.warning("Ошибка инициализации trial_sites в Scheduler: %s", e)
            self.trial_sites = frozenset()

    async def run_once(self) -> int:
        """Один проход планировщика; возвращает число отправленных уведомлений."""
        today_val = self.today()
        now_val = self.clock()
        self.store.expire_past(today_val)
        interval_fn = None
        if self.billing is not None:
            from .billing import poll_interval_for_tier

            def _tier_for(sub: Subscription):
                owner_id = self.store.group_owner(sub.id) if sub.chat_id < 0 and hasattr(self.store, "group_owner") else None
                return self.billing.effective_for_sub(sub.id, sub.chat_id, owner_id=owner_id, now=now_val)

            def interval_fn(sub: Subscription, d: date) -> int:
                return poll_interval_for_tier(sub.depart, d, _tier_for(sub).poll_intervals)

        due = self.store.due(now_val, today_val, interval_fn=interval_fn)
        if not due:
            return 0

        groups: dict[tuple[Any, ...], list[Subscription]] = {}
        for sub in due:
            groups.setdefault(sub.group_key(), []).append(sub)

        # Сортируем группы: сначала группы, у которых вылет ближе (минимальная дата вылета),
        # при равенстве — по давности последней проверки (самые просроченные первыми).
        def _sub_depart(s: Subscription) -> date:
            try:
                dep = getattr(s, "depart", None)
                if dep is None and hasattr(s, "query"):
                    try:
                        dep = s.query().depart
                    except Exception:
                        dep = None
                if isinstance(dep, datetime):
                    return dep.date()
                if isinstance(dep, date):
                    return dep
                if isinstance(dep, str):
                    try:
                        return date.fromisoformat(dep.strip())
                    except Exception:
                        pass
            except Exception as e:
                log.warning("Ошибка определения даты вылета подписки: %s", e)
            return date.max

        def _group_min_depart(subs: list[Subscription]) -> date:
            deps = [_sub_depart(s) for s in subs]
            return min(deps) if deps else date.max

        def _group_staleness(subs: list[Subscription]) -> float:
            checks = [s.last_checked_at for s in subs]
            if any(c is None for c in checks):
                return float("-inf")
            return min(c for c in checks if c is not None)

        def _group_tier_rank(subs: list[Subscription]) -> int:
            if self.billing is None:
                return 0
            best_rank = 2
            for s in subs:
                tier = _tier_for(s)
                rank = tier.rank
                # Анти-голодание: Free-подписка, просроченная в 2+ раза, временно поднимается к tier 1.
                if rank == 2 and s.last_checked_at is not None:
                    base_int = interval_fn(s, today_val) if interval_fn is not None else 3600
                    if (now_val - s.last_checked_at) >= 2 * base_int:
                        rank = 1
                if rank < best_rank:
                    best_rank = rank
            return best_rank

        def _group_sort_key(item: tuple[Any, list[Subscription]]) -> tuple[int, date, float]:
            try:
                return (_group_tier_rank(item[1]), _group_min_depart(item[1]), _group_staleness(item[1]))
            except Exception as e:
                log.warning("Ошибка вычисления ключа сортировки группы подписок: %s", e)
                return (2, date.max, _group_staleness(item[1]))

        sorted_groups = sorted(groups.items(), key=_group_sort_key)
        if self.max_groups_per_run is not None and self.max_groups_per_run > 0:
            sorted_groups = sorted_groups[: self.max_groups_per_run]

        notifications_sent = 0

        for group_key, group_subs in sorted_groups:
            try:
                first_sub = group_subs[0]
                query = first_sub.query()
                # Минимум по маршруту в кэше ничего не говорит о цене выбранного вылета.
                if (self.prefilter is not None and not any(s.flight_filter or s.chat_id < 0 for s in group_subs)
                        and await self._prefilter_skips(group_subs, today_val)):
                    continue
                try:
                    results = await self.search_fn(query)
                except Exception:
                    log.exception("Ошибка поиска для группы %s", group_key)
                    continue

                try:
                    if not results:
                        log.info(
                            "Результаты поиска для группы %s пусты (вытеснение), пропускаем отметку проверенными",
                            group_key,
                        )
                        continue
                except Exception as e:
                    log.warning("Ошибка проверки пустых результатов группы %s: %s", group_key, e)

                assign_ids(results, now=self.clock())
                observed_at = None
                if self.history is not None:
                    try:
                        observed_at = self.clock()
                        await asyncio.to_thread(self.history.annotate, query, results, observed_at)
                    except Exception:
                        observed_at = None
                        log.exception("Ошибка истории цен для группы %s", group_key)

                for sub in group_subs:
                    try:
                        if sub.chat_id < 0:
                            if self.group_check and await self.group_check(sub, results, now_val):
                                notifications_sent += 1
                            continue
                        current = self.store.get(sub.id)
                        if current is None or not current.active:
                            continue
                        sub = current
                        sub_query = sub.query()
                        filtered, _ = apply_criteria(results, sub.criteria)
                        baggage, _ = filter_by_baggage(filtered, sub.baggage_mode)

                        try:
                            t_sites = getattr(self, "trial_sites", frozenset()) or frozenset()
                        except Exception as e:
                            log.warning("Ошибка чтения trial_sites: %s", e)
                            t_sites = frozenset()

                        candidates = [
                            o
                            for r in baggage
                            if r.ok and r.site not in t_sites
                            for o in r.offers
                            if o.currency == sub_query.currency
                            and (not sub.flight_filter or flight_filter(o) == sub.flight_filter)
                        ]
                        if not candidates:
                            self.store.mark_checked(sub.id, self.clock())
                            if self.billing is not None:
                                self.billing.record_check_result(sub.id, False, self.clock())
                            continue

                        best = min(candidates, key=lambda o: o.price)

                        now = self.clock()
                        if self.billing is not None:
                            self.billing.record_check_result(sub.id, True, now)
                        recent_prices: list[int] | None = None
                        if self.history is not None and not sub.flight_filter:
                            try:
                                route_prices = await asyncio.to_thread(
                                    self.history.route_search_minima,
                                    sub_query,
                                    now - self.rules.median_window_seconds,
                                    now,
                                )
                                if len(route_prices) >= self.rules.median_min_points:
                                    recent_prices = route_prices
                            except Exception:
                                log.exception(
                                    "Ошибка истории цен маршрута для подписки %s", sub.id
                                )

                        if recent_prices is None:
                            recent_prices = self.store.recent_prices(
                                sub.id, now - self.rules.median_window_seconds
                            )

                        ref = self.store.first_price(sub.id)
                        reasons = evaluate(
                            sub,
                            best.price,
                            best.offer_id,
                            now,
                            recent_prices,
                            self.rules,
                            reference_price=ref,
                        )

                        initial = {}
                        if self.notify_card is not None and ref is None and not sub.last_notified_price:
                            initial["initial_card"] = Notice("", Change(sub_query, best)).dumps()
                        self.store.record_price(
                            sub.id, best.price, best.currency, best.offer_id, now, **initial
                        )
                        self.store.mark_checked(sub.id, now)

                        if reasons:
                            extra_lines: list[str] | None = None
                            if self.history is not None and not sub.flight_filter:
                                try:
                                    stats = await asyncio.to_thread(
                                        self.history.route_stats, sub_query
                                    )
                                    try:
                                        curve = await asyncio.to_thread(self.history.price_curve)
                                    except Exception:
                                        curve = None

                                    try:
                                        dep_val = sub_query.depart
                                        if isinstance(dep_val, datetime):
                                            dep_date = dep_val.date()
                                        elif isinstance(dep_val, date):
                                            dep_date = dep_val
                                        elif isinstance(dep_val, str):
                                            dep_date = date.fromisoformat(dep_val.strip())
                                        else:
                                            dep_date = None
                                        d = (dep_date - today_val).days if dep_date is not None else None
                                        adv = advice.build_advice(stats, d, curve=curve)
                                        if adv is not None:
                                            adv_lines = advice.format_advice(adv)
                                            if adv_lines:
                                                extra_lines = [adv_lines[0]] if adv.verdict != "neutral" else None
                                    except Exception:
                                        log.exception(
                                            "Ошибка расчёта совета для подписки %s", sub.id
                                        )
                                except Exception:
                                    log.exception(
                                        "Ошибка расчёта аналитики для подписки %s", sub.id
                                    )
                                    extra_lines = None

                            try:
                                card_args = {}
                                if self.notify_card is not None:
                                    last = Notice.load(sub_query, self.store.card(sub.id))
                                    baseline = sub.last_notified_price or ref
                                    notice = make_notice(sub_query, best, candidates, baseline, last, reasons,
                                                         sub.threshold, (extra_lines or [""])[0])
                                    card_args["card"] = notice.dumps()
                                    await self.notify_card(sub, notice)
                                else:
                                    text = build_notification(sub, best, reasons, now=now, extra_lines=extra_lines)
                                    await self.notify_fn(sub.chat_id, text, build_notification_markup(sub, best))
                                self.store.record_notification(
                                    sub.id, best.offer_id, best.price, reasons, now, **card_args
                                )
                                notifications_sent += 1
                            except Exception:
                                log.exception(
                                    "Ошибка отправки уведомления для подписки %s", sub.id
                                )
                    except Exception:
                        log.exception("Ошибка обработки подписки %s", sub.id)
                # Один прогноз на весь поиск после отправки уведомлений, включая тихие проверки.
                if observed_at is not None and self.forecast_settings and self.forecast_settings.forecast_enabled:
                    await asyncio.to_thread(self._shadow_forecast, query, results, observed_at)
            except Exception:
                log.exception("Ошибка обработки группы %s", group_key)

        return notifications_sent

    def _shadow_forecast(self, query: Query, results: list[SiteResult], observed_at: float) -> None:
        """Измеряем вероятность по маршруту независимо от фильтров отдельных подписок."""
        if self.history is None or self.forecast_settings is None:
            return
        try:
            price = min((
                offer.price for result in results
                if result.ok and not result.cached and result.cached_age is None and not result.partial
                and result.site not in CACHED_PRICE_SITES
                for offer in result.offers if offer.currency == query.currency
                and matches_forecast_trip(query.depart, query.return_date, offer)
            ), default=None)
            if price is None:
                return
            points = checked_forecasts(
                self.history, self.forecast_settings, query, (observed_at, price), self.clock(), shadow=True,
            )
            for point in points:
                if point.drop_prob is not None:
                    log.info("Теневой прогноз по подпискам на %d дн., вероятность снижения %.3f",
                             point.days, point.drop_prob)
        except Exception as exc:  # noqa: BLE001 — сбои модели не должны влиять на подписки.
            log.warning("Теневой прогноз недоступен (%s)", type(exc).__name__)

    async def _prefilter_skips(self, group_subs: list[Subscription], today_val: date) -> bool:
        """Кэш изменения не показывает: сбор пропущен, срок подписок перенесён, как после обычной проверки."""
        decision = await self.prefilter.check(group_subs, self.clock(), today_val)
        if decision.collect:
            return False
        now = self.clock()
        for sub in group_subs:
            self.store.mark_checked(sub.id, now)
        return True

    async def run_forever(self, tick_seconds: float = 300.0) -> None:
        """Бесконечный цикл run_once; ошибки логируются, asyncio.CancelledError пробрасывается."""
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Ошибка во время прохода планировщика")
            await asyncio.sleep(tick_seconds)


__all__ = ["Scheduler", "build_notification", "build_notification_markup"]
