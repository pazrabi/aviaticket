"""Значки «За облаками» для нативных кнопок Telegram."""

from __future__ import annotations

from .preferences import View

# https://t.me/addemoji/aviaticket. Ключи совпадают с именами файлов в docs/clouds/icons.
# Первое поле — запасной Unicode на кнопке, второе — строковый custom_emoji_id.
PACK = {
    "flight": ("✈️", "5285060646180796581"),
    "search": ("🔎", "5285395374457009585"),
    "ticket": ("🎫", "5285401254267234262"),
    "date": ("📅", "5285230082640623370"),
    "bag": ("🧳", "5285185097153166904"),
    "bell": ("🔔", "5284987923794538477"),
    "drop": ("📉", "5285504144503778243"),
    "rise": ("📈", "5285345544246440830"),
    "clock": ("🕒", "5285095989466677466"),
    "info": ("ℹ️", "5285246480825757999"),
    "price": ("💰", "5285531108308461413"),
    "goal": ("🎯", "5285402044541220488"),
    "hist": ("📊", "5285393673649960611"),
    "trip": ("🔄", "5285093240687603670"),
    "choice": ("🔀", "5282890210227563106"),
    "done": ("✅", "5285510672854068998"),
    "moon": ("🌙", "5282863770408892837"),
    "sun": ("☀️", "5285266083056501862"),
    "mail": ("✉️", "5285309256067757903"),
    "filter": ("🎛️", "5285205949219386055"),
    "plane": ("🛫", "5282935831370183258"),
    "user": ("👤", "5282900127307050525"),
    "origin": ("📍", "5283254625317730769"),
    "pin": ("📌", "5283280794553463658"),
}

# В паке и старых клавиатурах встречаются разные варианты одного значка.
_SYMBOLS = {symbol.removesuffix("\ufe0f"): symbol for symbol, _ in PACK.values()}
_SYMBOLS.update({"🔍": "🔎", "🕓": "🕒", "⏱": "🕒", "🔁": "🔄", "🎚": "🎛️"})


def icon_ids(raw: str) -> dict[str, str]:
    """По умолчанию используем опубликованный набор. Явный список заменяет его целиком."""
    if not raw.strip():
        return dict(PACK.values())
    if raw.strip() == "0":
        return {}
    result = {}
    for pair in raw.split(","):
        name, _, value = pair.strip().partition("=")
        if name in PACK and 1 <= len(value) <= 20 and value.isascii() and value.isdigit() and int(value):
            result[PACK[name][0]] = value
    return result


def icon(view: View, key: str, label: str) -> str:
    return f"{PACK[key][0]} {label}" if view.icons else label


def _prefix(text: str) -> tuple[str | None, str]:
    symbol, _, label = text.partition(" ")
    return _SYMBOLS.get(symbol.removesuffix("\ufe0f")), label


def custom_icons(markup: dict, icons: dict[str, str]) -> dict:
    """Меняем только видимый префикс. Исходная разметка нужна при отказе Telegram."""
    if not icons or "inline_keyboard" not in markup:
        return markup
    rows = []
    changed = False
    for row in markup["inline_keyboard"]:
        buttons = []
        for button in row:
            symbol, label = _prefix(button["text"])
            if (
                label and symbol in icons and "icon_custom_emoji_id" not in button
                and not button.get("callback_data", "").startswith("adm:")
            ):
                button = {**button, "text": label, "icon_custom_emoji_id": icons[symbol]}
                changed = True
            buttons.append(button)
        rows.append(buttons)
    return {**markup, "inline_keyboard": rows} if changed else markup


def icon_rejected(error: dict) -> bool:
    """Ошибки файла, HTML, чата или неизменённого сообщения требуют своей обработки."""
    if error.get("error_code") not in (400, 403):
        return False
    description = str(error.get("description", "")).lower().replace("_", " ")
    return any(s in description for s in ("emoji", "premium", "button icon", "button type invalid"))


_MENU = {
    "menu:go": "search",
    "menu:history": "clock",
    "menu:track": "bell",
    "pay:menu": "ticket",
    "settings:open": "filter",
    "menu:help": "info",
    "view:open": "mail",
}
_ACTIONS = {
    "search": "search", "editdate": "date", "dates": "date", "baggage": "bag", "filters": "filter",
    "thr": "goal", "hist": "hist", "track": "bell", "submodes": "mail", "sug": "origin",
}
_MODES = {"all": "bell", "drop": "drop", "changes": "rise", "budget": "price"}


def dialog_label(view: View, data: str, text: str) -> str:
    """У существующих шагов диалога оформление определяется действием, а не переводом кнопки."""
    if not view.icons:
        # Выбор интервала в старой клавиатуре помечен как «✅ 🌙 ночь».
        marked = text.startswith("✅ ") and not data.endswith(":done")
        if marked:
            text = text[2:]
        prefix, rest = _prefix(text)
        return ("✓ " if marked else "") + (rest if prefix and rest else text)
    if not text[:1].isalpha() or _prefix(text)[0]:
        return text
    action, _, rest = data.partition(":")
    value = rest.partition(":")[2]
    key = _MENU.get(data) or _ACTIONS.get(action)
    if data == "sky:open":
        key = "moon" if view.scene() == "night" else "sun"
    elif action == "trip":
        key = "flight" if value == "one" else "trip"
    elif action == "submode":
        key = _MODES.get(value)
    elif action in {"pax", "adv"} and value == "menu":
        key = "user" if action == "pax" else "filter"
    return icon(view, key, text) if key else text
