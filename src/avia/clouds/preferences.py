"""Настройки представления. Временная форма живёт в кнопках, результат — в users.sqlite."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Индексы в клавиатуре постоянны, новые города добавляем в конец.
ZONES = (
    ("Москва", "Europe/Moscow"),
    ("Калининград", "Europe/Kaliningrad"),
    ("Самара", "Europe/Samara"),
    ("Екатеринбург", "Asia/Yekaterinburg"),
    ("Омск", "Asia/Omsk"),
    ("Новосибирск", "Asia/Novosibirsk"),
    ("Красноярск", "Asia/Krasnoyarsk"),
    ("Иркутск", "Asia/Irkutsk"),
    ("Якутск", "Asia/Yakutsk"),
    ("Владивосток", "Asia/Vladivostok"),
    ("Магадан", "Asia/Magadan"),
    ("Камчатка", "Asia/Kamchatka"),
    ("Минск", "Europe/Minsk"),
    ("Тбилиси", "Asia/Tbilisi"),
    ("Алматы", "Asia/Almaty"),
    ("Ташкент", "Asia/Tashkent"),
    ("Дубай", "Asia/Dubai"),
    ("Стамбул", "Europe/Istanbul"),
    ("Бангкок", "Asia/Bangkok"),
    ("Берлин", "Europe/Berlin"),
    ("Лондон", "Europe/London"),
    ("Париж", "Europe/Paris"),
    ("Пекин", "Asia/Shanghai"),
    ("Нью-Йорк", "America/New_York"),
    ("Ереван", "Asia/Yerevan"),
    ("Баку", "Asia/Baku"),
    ("Бишкек", "Asia/Bishkek"),
    ("Белград", "Europe/Belgrade"),
    ("Токио", "Asia/Tokyo"),
    ("Лос-Анджелес", "America/Los_Angeles"),
)
SKIES = {"sunset": "Фирменный закат", "dawn": "Утро", "day": "День", "dusk": "Вечер", "night": "Ночь"}
DELTAS = {"rub": "в рублях", "pct": "в процентах", "both": "₽ и %", "off": "скрыта"}
FIELDS = ("departure", "arrival", "baggage", "airline", "previous", "history")
FLAGS = (*FIELDS, "images", "cover", "cards", "caption", "icons")
PRESETS = {"short": (0, "rub"), "normal": (5, "rub"), "full": (63, "both")}


def sky(hour: int) -> str:
    """Сцены из обложки. Это не интервалы фильтров поиска и не расчёт восхода."""
    if 5 <= hour < 11:
        return "dawn"
    if 11 <= hour < 17:
        return "day"
    if 17 <= hour < 21:
        return "dusk"
    return "night"


def local_clock(zone: str, now: datetime | None = None) -> datetime | None:
    if not zone or len(zone) > 64:
        return None
    try:
        tz = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    return now.astimezone(tz) if now is not None else datetime.now(tz)


def zone_name(zone: str) -> str:
    return next((city for city, code in ZONES if zone == code), zone)


def find_zone(name: str) -> str | None:
    key = name.strip().casefold().replace("ё", "е")
    if key in {"петербург", "спб", "санкт-петербург", "казань", "сочи", "минводы"}:
        return "Europe/Moscow"
    if key in {"закат", "off"}:
        return ""
    for city, zone in ZONES:
        if key in {city.casefold(), zone.casefold()}:
            return zone
    return name if local_clock(name) else None


@dataclass(frozen=True)
class View:
    zone: str = ""
    cover: bool = True
    images: bool = True
    cards: bool = True
    caption: bool = False
    icons: bool = True
    departure: bool = True
    arrival: bool = False
    baggage: bool = True
    airline: bool = False
    previous: bool = False
    history: bool = False
    delta: str = "rub"

    def scene(self, now: datetime | None = None) -> str:
        clock = local_clock(self.zone, now)
        return sky(clock.hour) if clock else "sunset"

    def preset(self, key: str) -> View:
        mask, delta = PRESETS[key]
        return replace(self, delta=delta, **{k: bool(mask & (1 << i)) for i, k in enumerate(FIELDS)})

    def packed(self) -> str:
        """Меньше 64 байт с командой и действием. Часовой пояс сохраняется отдельно."""
        mask = sum(1 << i for i, key in enumerate(FLAGS) if getattr(self, key))
        return f"{mask:x}{list(DELTAS).index(self.delta)}"

    def unpacked(self, value: str) -> View:
        if not (2 <= len(value) <= 4 and value[-1] in "0123"):
            raise ValueError("Неверные настройки")
        bits = int(value[:-1], 16)
        if not 0 <= bits < (1 << len(FLAGS)):
            raise ValueError("Неверные флаги")
        return replace(
            self, delta=list(DELTAS)[int(value[-1])], **{k: bool(bits & (1 << i)) for i, k in enumerate(FLAGS)}
        )

    def dumps(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def load(cls, raw: str | None) -> View:
        try:
            values = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return cls()
        if not isinstance(values, dict):
            return cls()
        zone, delta = values.get("zone"), values.get("delta")
        return cls(
            zone=zone if isinstance(zone, str) and local_clock(zone) else "",
            delta=delta if isinstance(delta, str) and delta in DELTAS else "rub",
            **{key: values[key] for key in FLAGS if isinstance(values.get(key), bool)},
        )
