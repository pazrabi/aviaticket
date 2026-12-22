"""Один актуальный снимок на подписку. Кнопки прошлых сообщений не выбирают другой рейс."""

from __future__ import annotations

import json
import re
import secrets
from dataclasses import asdict, dataclass, fields, replace

from ..models import Leg, Offer, Query
from ..offers import normalize_airline
from .content import Change, clock, same_trip


def flight_filter(offer: Offer) -> str:
    """Привязка к расписанию обоих плеч. Продавец и цена могут меняться."""
    legs = []
    for leg in (offer, offer.back):
        if not leg:
            continue
        d, a = clock(leg), clock(leg, arrival=True)
        numbers = ",".join(re.sub(r"\s+", "", str(n)).upper() for n in leg.flight_numbers or [])
        identity = numbers or normalize_airline(leg.airline)
        if not (d and a and identity) or leg.transfers is None:
            return ""
        legs.append(f"{d}|{a}|{leg.transfers}|{identity}")
    return "/".join(legs)


def _encode(o: Offer | None, with_url: bool = False) -> dict | None:
    if o is None:
        return None
    # Для прежнего предложения сохраняются только условия. Старую ссылку показывать нельзя.
    return asdict(
        replace(
            o,
            url=o.url if with_url else None,
            alts=None,
            prev_price=None,
            prev_at=None,
            min_price=None,
            ticket_hash=None,
        )
    )


def _decode(data: dict | None) -> Offer | None:
    if not data:
        return None
    values = {f.name: data[f.name] for f in fields(Offer) if f.name in data}
    if values.get("back"):
        values["back"] = Leg(**values["back"])
    return Offer(**values)


@dataclass(frozen=True)
class Notice:
    key: str
    event: Change
    tip: str = ""

    def dumps(self) -> str:
        e = self.event
        data = {
            "key": self.key,
            "current": _encode(e.current, bool(self.key)),
            "before": e.before,
            "previous": _encode(e.previous),
            "former": _encode(e.former, True),
            "tip": self.tip,
            "threshold": e.threshold,
            "reasons": e.reasons,
        }
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def load(cls, q: Query, raw: str | None) -> Notice | None:
        if not raw:
            return None
        try:
            d = json.loads(raw)
            o = _decode(d["current"])
            if o is None or o.currency != q.currency:
                return None
            event = Change(
                q,
                o,
                d.get("before"),
                _decode(d.get("previous")),
                _decode(d.get("former")),
                tuple(d.get("reasons", ())),
                d.get("threshold"),
            )
            return cls(d["key"], event, d.get("tip", ""))
        except (KeyError, ValueError, TypeError, AttributeError):
            return None


def make_notice(
    q: Query,
    best: Offer,
    candidates: list[Offer],
    baseline: int | None,
    last: Notice | None,
    reasons: list[str],
    threshold: int | None,
    tip: str = "",
) -> Notice:
    old = last.event.current if last and last.event.current.price == baseline else None
    former = None
    if old and not same_trip(old, best):
        former = min((o for o in candidates if same_trip(old, o)), key=lambda o: o.price, default=None)
    event = Change(q, best, baseline, old, former, tuple(reasons), threshold)
    return Notice(secrets.token_hex(5), event, tip)
