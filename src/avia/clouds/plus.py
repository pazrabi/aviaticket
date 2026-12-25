"""Карточки Aviaticket Plus и их текстовые версии для Telegram."""
from __future__ import annotations

from typing import TYPE_CHECKING

from .canvas import ASSETS
from .messages import BLUE, GREEN, Page, Rows, btn

if TYPE_CHECKING:
    from ..billing import EffectiveTier

INTRO = (
    "С <b>Plus</b> проще поймать низкую цену.\n\n"
    "<i>Один вовремя купленный билет может сэкономить 2 000–5 000 ₽ "
    "и окупить Plus с первого перелёта.</i>"
)
BENEFITS = (
    "До <b>5 отслеживаний</b> сразу, можно закрепить конкретный вылет.\n"
    "Приоритетные проверки каждые <b>30–60 мин</b>.\n"
    "До <b>3 отслеживаний</b> в беседе.\n"
    "Быстрый поиск без ограничений, до <b>15 глубоких поисков</b> в день.\n"
    "Прогноз снижения цены на <b>5% и более</b> до вылета, когда достаточно данных."
)
TOPICS = {
    "watch": "Отслеживания",
    "group": "Беседы",
    "search": "Поиск",
    "predict": "Прогноз",
}


def card(name: str, caption: str, rows: Rows, *, images: bool, fallback: str = "") -> Page:
    asset = ASSETS / f"plus-{name}.jpg"
    return Page(
        fallback or caption, rows, asset.read_bytes if images else None,
        caption=caption, cover_key=asset.name,
    )


def overview(*, status: str, renew: bool, business: str, prices: dict[int, int], images: bool, forever: bool = False) -> Page:
    def buy(days: int):
        primary = days == 30
        action = "Продлить · " if primary and renew else ""
        unit = "дней" if primary else "дн."
        return btn(
            f"{action}{days} {unit} · {prices[days]} ⭐", f"pay:buy:plus_{days}d",
            GREEN if primary else BLUE,
        )

    rows = [] if forever else [[buy(30)], [buy(7), buy(90)]]
    if business:
        rows.append([btn(business, "pay:b2b:info", BLUE)])
    rows.extend([
        [btn("Сравнить", "pay:compare"), btn("Условия", "pay:terms")],
        [btn("‹ В меню", "menu:menu"), btn("Поддержка", "pay:support")],
    ])
    if forever:
        caption = status + "\n\nВсе возможности Aviaticket Plus и приоритетные проверки открыты бессрочно."
        return card("header", caption, rows, images=images)
    if renew:
        caption = status + "\n\nВсе отслеживания уже в приоритете. При продлении дни добавятся к текущему сроку."
        return card("header", caption, rows, images=images)
    caption = f"{status}\n\n{INTRO}" if status else INTRO
    fallback = f"<b>Aviaticket Plus</b>\n{status or 'Бесплатный тариф'}\n\n{BENEFITS}\n\n{INTRO}"
    return card("overview", caption, rows, images=images, fallback=fallback)


def comparison(free: EffectiveTier, status: str, *, images: bool) -> Page:
    rows = [
        [btn(TOPICS[key], f"pay:feature:{key}") for key in pair]
        for pair in (("watch", "group"), ("search", "predict"))
    ]
    rows.append([btn("‹ К выбору срока", "pay:menu", BLUE)])
    caption = (status + "\n\n" if status else "") + "О чём рассказать подробнее?"
    fallback = (
        "<b>Бесплатно → Aviaticket Plus</b>\n\n"
        f"Отслеживания · {free.trip_cap} → 5\n"
        "Выбор рейса · нет → да\n"
        "Проверки · 45–120 → 30–60 мин\n"
        f"В беседе · {free.chat_cap} → 3\n"
        f"Глубокий поиск · {free.daily_deep_limit} → 15 в день\n"
        "История цен · 7 → 30 дней\n"
        "Прогноз цены · нет → да\n\n" + caption
    )
    # При нестандартных лимитах фото с типовыми цифрами вводит в заблуждение.
    standard = (free.trip_cap, free.chat_cap, free.daily_deep_limit) == (1, 1, 0)
    return card("compare", caption, rows, images=images and standard, fallback=fallback)


def feature(key: str, free: EffectiveTier, *, images: bool) -> Page:
    quick = str(free.daily_search_limit) if free.daily_search_limit else "без ограничений"
    text = {
        "watch": (
            "<b>Следите за нужным рейсом</b>\n\n"
            "Улетаете после работы? Закрепите вылет в 18:30, чтобы получать уведомления именно о нём.\n\n"
            "С Plus доступно до <b>5 отслеживаний</b> сразу. Бот проверяет цены в первую очередь, "
            "каждые <b>30–60 минут</b>. Чем ближе вылет, тем чаще проверка.\n\n"
            f"Бесплатно бот следит за лучшей ценой на выбранную дату каждые 45–120 минут. "
            f"Лимит отслеживаний — {free.trip_cap}."
        ),
        "group": (
            "<b>Оповещения в беседе</b>\n\n"
            "Добавьте отслеживание в беседу. Выберите, когда бот напишет всем — при снижении цены "
            "на <b>3, 5 или 10%</b>.\n\n"
            "Если билет подешевеет на 500 ₽, четверо сэкономят 2 000 ₽. "
            "Пересылать цены вручную не придётся.\n\n"
            f"В одной беседе с Plus доступно до <b>3 отслеживаний</b>. Бесплатный лимит — {free.chat_cap}."
        ),
        "search": (
            "<b>Глубокий поиск</b>\n\n"
            "Быстрый поиск показывает первые результаты. Глубокий ждёт полной загрузки сайтов, "
            "чтобы найти больше рейсов на те же даты.\n\n"
            "В Plus быстрый поиск без ограничений. Глубокий можно запустить до <b>15 раз в день</b>.\n\n"
            f"Бесплатный тариф на день · быстрый поиск — {quick}, глубокий — {free.daily_deep_limit}."
        ),
        "predict": (
            "<b>Как работает прогноз цены</b>\n\n"
            "Когда данных достаточно, модель оценивает вероятность того, что до вылета билет "
            "подешевеет <b>на 5% или больше</b>.\n\n"
            "Например, при цене <b>10 000 ₽</b> вы увидите шанс купить билет за <b>9 500 ₽ или дешевле</b>. "
            "Цена может и вырасти.\n\n"
            "В Plus также видна история цен за <b>30 дней</b> и сайт, где билеты обычно дешевле. "
            "Бесплатно доступен график за 7 дней."
        ),
    }[key]
    rows = [[btn("‹ К сравнению", "pay:compare"), btn("Выбрать срок", "pay:menu", BLUE)]]
    return card("header", text, rows, images=images)
