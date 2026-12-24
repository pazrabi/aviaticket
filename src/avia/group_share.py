"""Передача одного выбранного поиска из личного чата в беседу по одноразовой ссылке."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from html import escape

from .clouds.content import dates, route, times
from .clouds.messages import btn
from .clouds.tracking import flight_filter
from .criteria import SearchCriteria
from .formatting import money
from .models import Offer, Query
from .offers import compute_offer_id
from .store import SearchSnapshot

SHARE_LABEL = "👥 Отслеживать в беседе"
EXPIRED = "Ссылка устарела. Снова откройте билет в личном чате и выберите беседу."


@dataclass
class Invite:
    owner: int
    expires: float
    query: Query
    baggage: str
    criteria: SearchCriteria
    flight: str
    offer: Offer
    observed: float
    target: tuple[int, int] | None = None


class Invites:
    """В публичной команде только непрозрачный ключ. После перезапуска ссылки истекают."""

    def __init__(self) -> None:
        self.items: OrderedDict[str, Invite] = OrderedDict()

    def add(self, user: int, snap: SearchSnapshot, offer: Offer, flight: str) -> str:
        now = time.monotonic()
        while self.items and (len(self.items) >= 1024 or next(iter(self.items.values())).expires <= now):
            self.items.popitem(last=False)
        key = secrets.token_urlsafe(15)
        observed = min(snap.created_at, offer.fetched_at or snap.created_at)
        self.items[key] = Invite(
            user, now + 900, snap.query, snap.baggage_mode, snap.criteria, flight, offer, observed
        )
        return key

    def lookup(self, key: str, user: int, target: tuple[int, int]) -> Invite:
        invite = self.items.get(key)
        if not invite or invite.expires <= time.monotonic():
            raise ValueError(EXPIRED)
        if invite.owner != user:
            raise ValueError("Подтвердить поездку может только автор запроса.")
        if invite.target is not None and invite.target != target:
            raise ValueError("Эта ссылка уже открыта в другой беседе или теме.")
        return invite

    def private_menu(
        self, user: int, snap: SearchSnapshot, offer_key: str, username: str, trial_sites: set[str]
    ) -> tuple[str, dict]:
        q = snap.query
        if q.currency != "RUB":
            raise ValueError("Для совместной поездки выберите цены в рублях.")
        offers = [
            o
            for o in (snap.pool or snap.flat)
            if o.price > 0
            and o.currency == q.currency
            and o.site not in trial_sites
            and bool(o.back) == bool(q.return_date)
        ]
        selected = next((o for o in offers if compute_offer_id(o) == offer_key), None)
        if not offers or (offer_key and not selected):
            raise ValueError("Билет недоступен. Обновите результаты поиска.")
        rows = []
        lines = [f"<b>{escape(route(q))}</b> · {dates(q)} · {q.adults} пасс."]
        conditions = q_filters(snap)
        if conditions:
            lines.append(escape(" · ".join(conditions)))
        lines.append("\nВыберите, за чем следить в беседе. Участники увидят только эту поездку и её условия.")
        choices = []
        if selected and (flight := flight_filter(selected)):
            choices.append((f"Вылет {times(selected, q.depart)}", selected, flight))
        choices.append(("Весь маршрут", min(offers, key=lambda o: o.price), ""))
        copies = []
        for label, offer, flight in choices:
            key = self.add(user, snap, offer, flight)
            payload = "trip_" + key
            rows.append(
                [
                    {
                        "text": f"{label} · {money(offer.price, q.currency)}",
                        "url": f"https://t.me/{username}?startgroup={payload}",
                        "style": "primary",
                    }
                ]
            )
            copies.append(
                [
                    {
                        "text": "Скопировать · " + label.lower(),
                        "copy_text": {"text": f"/trip@{username} {payload}"},
                    }
                ]
            )
        if selected and not flight_filter(selected):
            lines.append("У этого билета неполное расписание. Доступно отслеживание маршрута.")
        lines.append(
            "\nЕсли бот уже в группе, можно скопировать команду и отправить её в нужную тему. "
            "Ссылка действует 15 минут. Публикацию нужно подтвердить в беседе."
        )
        rows.extend(copies)
        rows.append([btn("К результатам", f"list:{snap.result_id}")])
        return "\n".join(lines), {"inline_keyboard": rows}


def q_filters(snap: SearchSnapshot) -> list[str]:
    conditions = snap.criteria.describe()
    if snap.baggage_mode != "any":
        conditions.insert(0, "с багажом" if snap.baggage_mode == "with" else "без багажа")
    return conditions
