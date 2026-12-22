"""КТ6, работа 2: OFFER_DATE_FROM_PAGE — дата вылета со страницы там, где парсер брал её из запроса.

Слепые места (код a1fbd8b): ozon_travel (JSON и текстовый запасной разбор) и текстовый разбор yandex_travel
подписывают билет датой запроса, и filter_wrong_dates не видит, что сайт показал другой день.
Дата на странице (снимки tests/fixtures, без изменений):
- ozon JSON: параметр dates= ссылки карточки $.state.flights[i].cardClickAction.link
  (d2026-12-01 в одну сторону, d2026-12-01d2026-12-08 туда-обратно);
- ozon текст: строка «1 декабря, 1 пасс, …» / «1 — 8 декабря, 1 пасс, …» (2-я строка снимков);
- yandex текст: строка над «N пассажир…»: «10 декабря» / «С 16 декабря до 20 декабря» (2-я строка).
Снимки не меняются: копии правятся в памяти и только в полях, которые в снимке уже есть.
Новые функции импортируются внутри тестов: на базе без флага модуль собирается и падают только нужные тесты.
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
from typing import Any
import urllib.parse

import pytest
import yaml

from avia import phone_check
from avia.collector import Snapshot
from avia.config import Settings, SiteConfig
from avia.models import Offer, Query
from avia.parsers import PARSERS
from avia.pipeline import ParserEmptyError, _process_snapshot, _quick_parse_offers, filter_wrong_dates
from avia.sites import build_url
from avia.yandex_ids import city_id

FLAG = "OFFER_DATE_FROM_PAGE"
TESTS = Path(__file__).parent
FIXTURES = TESTS / "fixtures"
GOLDEN = TESTS / "offer_date_from_page_flag0.json"
SITES = {s["name"]: SiteConfig(**s) for s in yaml.safe_load(
    (TESTS.parent / "config" / "sites.yaml").read_text(encoding="utf-8"))["sites"]}

# Адреса ответов, по которым парсеры узнают свой JSON (как в test_parsers_negative.SITE_CASES)
PAYLOAD_URL = {
    "aviasales": "https://www.aviasales.ru/search/v3.2/results?search_id=test",
    "kupibilet": "https://api-rs-lb.kupibilet.ru/frontend_search",
    "ozon_travel": (FIXTURES / "ozon_travel" / "widget_url.txt").read_text(encoding="utf-8").strip(),
    "ttravel": "https://www.tbank-online.com/api/travel/flight/search/startStreaming?sessionId=test",
    "tutu": "https://offers-api.tutu.ru/avia/offers/v2",
    "yandex_travel": "https://travel.yandex.ru/api/avia/search/results?qid=test_qid&cont=0",
}
# id городов tutu — из ссылок pinLink снимков (route[0]=491-12122026-117, 74-16122026-236); без сети
TUTU_IDS = {"MOW": "491", "ALA": "117", "KUF": "74", "EVN": "236"}


def _q(origin: str, dest: str, depart: date, back: date | None = None, adults: int = 1) -> Query:
    return Query(origin, dest, depart, adults=adults, return_date=back)


D = date
# Снимок и запрос на те же даты, что в снимке (даты сайтов со страницы сверены по самим снимкам)
CASES: list[tuple[str, str, Query]] = [
    ("aviasales", "results_final_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 10))),
    ("aviasales", "results_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 10))),
    ("aviasales", "results_partial_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 10))),
    ("aviasales", "results_rt_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 20))),
    ("kupibilet", "search_full_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("kupibilet", "search_quick_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("kupibilet", "search_rt_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 12), D(2026, 12, 16))),
    ("ozon_travel", "search_oneway_kuf_evn_0112_widget.json", _q("KUF", "EVN", D(2026, 12, 1))),
    ("ozon_travel", "search_rt_kuf_evn_0112_0812_widget.json", _q("KUF", "EVN", D(2026, 12, 1), D(2026, 12, 8))),
    ("ozon_travel", "search_oneway_kuf_evn_0112_page.txt", _q("KUF", "EVN", D(2026, 12, 1))),
    ("ozon_travel", "text_only_oneway_kuf_evn_0112_page.txt", _q("KUF", "EVN", D(2026, 12, 1))),
    ("ozon_travel", "text_only_oneway_kuf_evn_0412_page.txt", _q("KUF", "EVN", D(2026, 12, 4))),
    ("ozon_travel", "text_rt_kuf_evn_0112_0812_page.txt", _q("KUF", "EVN", D(2026, 12, 1), D(2026, 12, 8))),
    ("ttravel", "search_ow_kuf_mow_1210.json", _q("KUF", "MOW", D(2026, 12, 10))),
    ("ttravel", "search_rt_kuf_svo_1210_1217.json", _q("KUF", "SVO", D(2026, 12, 10), D(2026, 12, 17))),
    ("tutu", "offers_first_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("tutu", "offers_last_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("tutu", "offers_rt_a_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 20))),
    ("tutu", "offers_rt_cheapest_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 8), D(2026, 12, 13))),
    ("tutu", "offers_rt_final_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 20))),
    ("yandex_travel", "results_cont0_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("yandex_travel", "results_cont_last_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 12))),
    ("yandex_travel", "results_rt_a_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 22))),
    ("yandex_travel", "results_rt_b_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 22))),
    ("yandex_travel", "results_rt_final_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 22))),
    ("yandex_travel", "text_only_oneway_mow_led_1012_page.txt", _q("MOW", "LED", D(2026, 12, 10))),
    ("yandex_travel", "../yandex_rt_text_kuf_evn.json", _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 20), 4)),
]
CASE_IDS = [f"{site}/{Path(name).name}" for site, name, _ in CASES]


def _shift(q: Query, days: int) -> Query:
    """Тот же запрос на days дней раньше или позже (и туда, и обратно)."""
    back = q.return_date + timedelta(days=days) if q.return_date else None
    return dataclasses.replace(q, depart=q.depart + timedelta(days=days), return_date=back)


def _extra(site: str, q: Query) -> dict[str, str] | None:
    """Подстановки resolve_extra без сети: id tutu из снимков, id Яндекса из таблицы yandex_ids.STATIC_CITIES."""
    if site == "tutu":
        return {"origin_id": TUTU_IDS[q.origin], "destination_id": TUTU_IDS[q.destination],
                "origin_seo": q.origin.lower(), "destination_seo": q.destination.lower()}
    if site == "yandex_travel":
        return {"origin_id": city_id(q.origin), "destination_id": city_id(q.destination)}
    return None


def _page_url(site: str, q: Query) -> str:
    return build_url(SITES[site], q, extra=_extra(site, q))


def _body(site: str, name: str) -> str:
    return (FIXTURES / site / name).read_text(encoding="utf-8")


def _snapshot(site: str, name: str, q: Query, body: str | None = None) -> Snapshot:
    """Снимок как от телефона: адрес страницы — шаблон сайта для этого запроса."""
    body = _body(site, name) if body is None else body
    if name.endswith(".txt"):
        return Snapshot(url=_page_url(site, q), text=body, json_payloads=[])
    if name.startswith("../"):  # снимок yandex целиком: текст страницы без JSON
        return Snapshot(url=_page_url(site, q), text=json.loads(body)["text"], json_payloads=[])
    return Snapshot(url=_page_url(site, q), text="", json_payloads=[(PAYLOAD_URL[site], body)])


def _settings(tmp_path: Path, site: str) -> Settings:
    return Settings(sites=[SITES[site]], storage_dir=tmp_path, debug_dir=tmp_path / "debug")


def _canon(offers: Any, *, legacy: bool = False) -> str:
    """Все поля всех офферов (и счётчики разбора) — строка для сравнения байт в байт."""
    meta = {"total": getattr(offers, "total", None), "skipped": getattr(offers, "skipped", None)}
    rows = [dataclasses.asdict(o) for o in offers]
    if legacy:
        # В эталоне a1fbd8b время стыковки ещё не сохранялось. Все исходные поля
        # сверяем с прежним эталоном, новое — в тестах соответствующих парсеров.
        for row in rows:
            row.pop("layover_times", None)
            if row.get("back"):
                row["back"].pop("layover_times", None)
    return json.dumps({"meta": meta, "offers": rows}, ensure_ascii=False, sort_keys=True)


def _parse(site: str, snap: Snapshot, q: Query) -> list[Offer]:
    return PARSERS[site](snap, q)


def _pipe(site: str, snap: Snapshot, q: Query, tmp_path: Path) -> list[Offer]:
    """Основной путь: _process_snapshot; «сайт вернул другие даты» — пустой список."""
    try:
        offers, _, _ = asyncio.run(_process_snapshot(SITES[site], snap, q, _settings(tmp_path, site)))
    except ParserEmptyError as exc:
        if "другие даты" not in str(exc):
            raise
        return []
    return offers


def _pipe_canon(site: str, snap: Snapshot, q: Query, tmp_path: Path, *, legacy: bool = False) -> str:
    try:
        offers, page_url, partial = asyncio.run(_process_snapshot(SITES[site], snap, q, _settings(tmp_path, site)))
    except ParserEmptyError as exc:
        return json.dumps({"error": str(exc)}, ensure_ascii=False)
    return json.dumps({"page_url": page_url, "partial": partial, "offers": json.loads(_canon(offers, legacy=legacy))},
                      ensure_ascii=False, sort_keys=True)


@pytest.fixture
def flag(monkeypatch):
    """Явно ставит флаг (None — переменной нет): тесты не зависят от OFFER_DATE_FROM_PAGE в окружении прогона."""
    def set_flag(value: str | None) -> None:
        if value is None:
            monkeypatch.delenv(FLAG, raising=False)
        else:
            monkeypatch.setenv(FLAG, value)
    set_flag(None)
    return set_flag


# --- Настройки ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("raw", "expected"), [
    (None, False), ("", False), ("  ", False), ("0", False), ("false", False), ("no", False), ("off", False),
    ("1", True), (" 1 ", True), ("true", True), ("TRUE", True), ("yes", True), ("on", True),
])
def test_settings_read_flag(monkeypatch, raw, expected):
    from avia.config import load_settings

    if raw is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, raw)
    assert load_settings().offer_date_from_page is expected


def test_settings_default_is_off():
    assert Settings(sites=[]).offer_date_from_page is False


@pytest.mark.parametrize("raw", ["2", "-1", "abc", "да", "1.0"])
def test_settings_reject_bad_value_at_start(monkeypatch, raw):
    from avia.config import load_settings

    monkeypatch.setenv(FLAG, raw)
    with pytest.raises(ValueError, match=r"OFFER_DATE_FROM_PAGE=.*0 или 1"):
        load_settings()


# --- Копии снимков: дата на странице другая или её нет ----------------------------------------------------------

def _ozon_link_dates(body: str, old: str, new: str) -> str:
    """Ozon JSON: меняет значение параметра dates= во всех ссылках, где он есть (cardClickAction.link и др.)."""
    assert f"dates={old}&" in body
    return body.replace(f"dates={old}&", f"dates={new}&")


def _ozon_drop_link_dates(body: str) -> str:
    """Ozon JSON: убирает параметр dates= из ссылок — даты на странице нет (base64 backToSerp не трогаем)."""
    out = re.sub(r"&dates=d[0-9d-]+(?=&|\")", "", body)
    assert out != body and "&dates=" not in out
    return out


def _replace_line(body: str, old: str, new: str | None) -> str:
    """Текстовый снимок: заменяет (None — убирает) ровно одну строку."""
    lines = body.splitlines(keepends=True)
    hits = [i for i, line in enumerate(lines) if line.strip() == old]
    assert len(hits) == 1, (old, hits)
    i = hits[0]
    lines[i] = "" if new is None else lines[i].replace(old, new)
    return "".join(lines)


def _yandex_rt_text(old: str, new: str | None) -> str:
    """Снимок yandex туда-обратно (JSON с текстом страницы): правит строку текста, остальное как есть."""
    data = json.loads(_body("yandex_travel", "../yandex_rt_text_kuf_evn.json"))
    data["text"] = _replace_line(data["text"], old, new)
    return json.dumps(data, ensure_ascii=False)


OZ_OW, OZ_RT = "search_oneway_kuf_evn_0112_widget.json", "search_rt_kuf_evn_0112_0812_widget.json"
OZ_T1, OZ_T4, OZ_TRT = ("text_only_oneway_kuf_evn_0112_page.txt", "text_only_oneway_kuf_evn_0412_page.txt",
                        "text_rt_kuf_evn_0112_0812_page.txt")
YA_T, YA_TRT = "text_only_oneway_mow_led_1012_page.txt", "../yandex_rt_text_kuf_evn.json"
YA_RT_HEAD = "С\xa016\xa0декабря до\xa020\xa0декабря"  # строка 2 текста снимка, пробелы неразрывные
YA_RT_NEW_YEAR = "С\xa031\xa0декабря до\xa04\xa0января"
OZ_RT_HEAD = "1 — 8 декабря, 1 пасс, эконом и комфорт"
OZ_RT_NEW_YEAR = "31 декабря — 7 января, 1 пасс, эконом и комфорт"
Q_OZ = _q("KUF", "EVN", D(2026, 12, 1))
Q_OZ_RT = _q("KUF", "EVN", D(2026, 12, 1), D(2026, 12, 8))
Q_YA = _q("MOW", "LED", D(2026, 12, 10))
Q_YA_RT = _q("KUF", "EVN", D(2026, 12, 16), D(2026, 12, 20), 4)

# Дата на странице на день позже запроса: (сайт, снимок, правка копии, запрос, ожидаемая дата туда, обратно)
PAGE_LATER = [
    ("ozon_travel", OZ_OW, lambda b: _ozon_link_dates(b, "d2026-12-01", "d2026-12-02"), Q_OZ, "2026-12-02", None),
    ("ozon_travel", OZ_RT, lambda b: _ozon_link_dates(b, "d2026-12-01d2026-12-08", "d2026-12-02d2026-12-08"),
     Q_OZ_RT, "2026-12-02", "2026-12-08"),
    ("ozon_travel", OZ_RT, lambda b: _ozon_link_dates(b, "d2026-12-01d2026-12-08", "d2026-12-01d2026-12-09"),
     Q_OZ_RT, "2026-12-01", "2026-12-09"),
    ("ozon_travel", OZ_T1, lambda b: _replace_line(b, "1 декабря, 1 пасс, эконом и комфорт",
                                                    "2 декабря, 1 пасс, эконом и комфорт"), Q_OZ, "2026-12-02", None),
    ("ozon_travel", OZ_T4, lambda b: _replace_line(b, "4 декабря, 1 пасс, эконом и комфорт",
                                                    "5 декабря, 1 пасс, эконом и комфорт"),
     _q("KUF", "EVN", D(2026, 12, 4)), "2026-12-05", None),
    ("ozon_travel", OZ_TRT, lambda b: _replace_line(b, "1 — 8 декабря, 1 пасс, эконом и комфорт",
                                                     "2 — 8 декабря, 1 пасс, эконом и комфорт"),
     Q_OZ_RT, "2026-12-02", "2026-12-08"),
    ("ozon_travel", OZ_TRT, lambda b: _replace_line(b, "1 — 8 декабря, 1 пасс, эконом и комфорт",
                                                     "1 — 9 декабря, 1 пасс, эконом и комфорт"),
     Q_OZ_RT, "2026-12-01", "2026-12-09"),
    ("yandex_travel", YA_T, lambda b: _replace_line(b, "10\xa0декабря", "11\xa0декабря"), Q_YA, "2026-12-11", None),
    ("yandex_travel", YA_TRT, lambda b: _yandex_rt_text(YA_RT_HEAD, "С\xa017\xa0декабря до\xa020\xa0декабря"),
     Q_YA_RT, "2026-12-17", "2026-12-20"),
    ("yandex_travel", YA_TRT, lambda b: _yandex_rt_text(YA_RT_HEAD, "С\xa016\xa0декабря до\xa021\xa0декабря"),
     Q_YA_RT, "2026-12-16", "2026-12-21"),
    # заголовок с двумя месяцами через Новый год: страница 31.12, запрос 30.12
    ("ozon_travel", OZ_TRT, lambda b: _replace_line(b, OZ_RT_HEAD, OZ_RT_NEW_YEAR),
     _q("KUF", "EVN", D(2026, 12, 30), D(2027, 1, 7)), "2026-12-31", "2027-01-07"),
    ("yandex_travel", YA_TRT, lambda b: _yandex_rt_text(YA_RT_HEAD, YA_RT_NEW_YEAR),
     _q("KUF", "EVN", D(2026, 12, 30), D(2027, 1, 4), 4), "2026-12-31", "2027-01-04"),
]
PAGE_LATER_IDS = ["ozon_json_ow", "ozon_json_rt_there", "ozon_json_rt_back", "ozon_text_0112", "ozon_text_0412",
                  "ozon_text_rt_there", "ozon_text_rt_back", "yandex_text_ow", "yandex_text_rt_there",
                  "yandex_text_rt_back", "ozon_text_rt_new_year", "yandex_text_rt_new_year"]


@pytest.mark.parametrize(("site", "name", "edit", "q", "there", "back"), PAGE_LATER, ids=PAGE_LATER_IDS)
def test_page_date_later_than_query_drops_offers(flag, site, name, edit, q, there, back):
    """Копия снимка, где дата выдачи на день позже запроса: при флаге 1 все офферы — с датой страницы и отбрасываются."""
    snap = _snapshot(site, name, q, edit(_body(site, name)))
    flag("1")

    offers = _parse(site, snap, q)
    kept, dropped = filter_wrong_dates(offers, q)

    assert offers
    assert {o.depart_at[:10] for o in offers} == {there}
    if back:
        assert {o.back.depart_at[:10] for o in offers} == {back}
    assert kept == [] and dropped == len(offers)


BLIND = [(site, name, q) for site, name, q in CASES if (site, name) in {
    ("ozon_travel", OZ_OW), ("ozon_travel", OZ_RT), ("ozon_travel", OZ_T1), ("ozon_travel", OZ_T4),
    ("ozon_travel", OZ_TRT), ("ozon_travel", "search_oneway_kuf_evn_0112_page.txt"),
    ("yandex_travel", YA_T), ("yandex_travel", YA_TRT)}]
BLIND_IDS = [f"{site}/{Path(name).name}" for site, name, _ in BLIND]


@pytest.mark.parametrize(("site", "name", "q"), BLIND, ids=BLIND_IDS)
def test_unchanged_snapshot_query_day_earlier_drops_offers(flag, site, name, q):
    """Снимок без правок, запрос на день раньше: при флаге 1 офферы с датой страницы отбрасываются, при 0 — как сейчас."""
    earlier = _shift(q, -1)
    snap = _snapshot(site, name, earlier)

    flag("0")
    blind = _parse(site, snap, earlier)
    flag("1")
    seen = _parse(site, snap, earlier)

    assert blind and filter_wrong_dates(blind, earlier)[1] == 0  # сейчас: подписаны датой запроса, проходят
    assert {o.depart_at[:10] for o in seen} == {q.depart.isoformat()}
    assert filter_wrong_dates(seen, earlier) == ([], len(seen))


@pytest.mark.parametrize(("site", "name", "q"), BLIND, ids=BLIND_IDS)
def test_unchanged_snapshot_right_date_same_offers(flag, site, name, q, tmp_path):
    """Снимок с правильной датой: при флаге 1 офферы те же, что сейчас, — все поля, и после _process_snapshot."""
    snap = _snapshot(site, name, q)

    flag("0")
    raw0, pipe0 = _canon(_parse(site, snap, q)), _pipe_canon(site, snap, q, tmp_path)
    flag("1")
    raw1, pipe1 = _canon(_parse(site, snap, q)), _pipe_canon(site, snap, q, tmp_path)

    assert json.loads(raw0)["offers"]
    assert raw1 == raw0
    assert pipe1 == pipe0


# Даты на странице нет вовсе: (сайт, снимок, правка, запрос)
NO_PAGE_DATE = [
    ("ozon_travel", OZ_OW, _ozon_drop_link_dates, Q_OZ),
    ("ozon_travel", OZ_RT, _ozon_drop_link_dates, Q_OZ_RT),
    ("ozon_travel", OZ_T1, lambda b: _replace_line(b, "1 декабря, 1 пасс, эконом и комфорт", None), Q_OZ),
    ("ozon_travel", OZ_TRT, lambda b: _replace_line(b, "1 — 8 декабря, 1 пасс, эконом и комфорт", None), Q_OZ_RT),
    ("yandex_travel", YA_T, lambda b: _replace_line(b, "10\xa0декабря", None), Q_YA),
    ("yandex_travel", YA_TRT, lambda b: _yandex_rt_text(YA_RT_HEAD, None), Q_YA_RT),
]
NO_PAGE_DATE_IDS = ["ozon_json_ow", "ozon_json_rt", "ozon_text_ow", "ozon_text_rt", "yandex_text_ow", "yandex_text_rt"]


@pytest.mark.parametrize("shift", [0, -1], ids=["same_day", "query_day_earlier"])
@pytest.mark.parametrize(("site", "name", "edit", "q"), NO_PAGE_DATE, ids=NO_PAGE_DATE_IDS)
def test_no_date_on_page_keeps_query_date(flag, site, name, edit, q, shift):
    """Даты на странице нет: дата из запроса, как сейчас; оффер не отбрасывается."""
    q = _shift(q, shift)
    snap = _snapshot(site, name, q, edit(_body(site, name)))

    flag("0")
    before = _canon(_parse(site, snap, q))
    flag("1")
    offers = _parse(site, snap, q)

    assert offers and _canon(offers) == before
    assert {o.depart_at[:10] for o in offers} == {q.depart.isoformat()}
    assert filter_wrong_dates(offers, q)[1] == 0


@pytest.mark.parametrize(("site", "name", "edit", "q"), [
    ("ozon_travel", OZ_TRT, lambda b: _replace_line(b, OZ_RT_HEAD, OZ_RT_NEW_YEAR),
     _q("KUF", "EVN", D(2026, 12, 31), D(2027, 1, 7))),
    ("yandex_travel", YA_TRT, lambda b: _yandex_rt_text(YA_RT_HEAD, YA_RT_NEW_YEAR),
     _q("KUF", "EVN", D(2026, 12, 31), D(2027, 1, 4), 4)),
], ids=["ozon_text_rt", "yandex_text_rt"])
def test_header_across_new_year_right_date_kept(flag, site, name, edit, q):
    """Заголовок «31 декабря — 7 января» при запросе на эти даты: год обратно — следующий, офферы те же и не отброшены."""
    snap = _snapshot(site, name, q, edit(_body(site, name)))

    flag("0")
    before = _canon(_parse(site, snap, q))
    flag("1")
    offers = _parse(site, snap, q)

    assert offers and _canon(offers) == before
    assert {(o.depart_at[:10], o.back.depart_at[:10]) for o in offers} == {
        (q.depart.isoformat(), q.return_date.isoformat())}
    assert filter_wrong_dates(offers, q)[1] == 0


@pytest.mark.parametrize("value", ["abc", "2", "да"])
def test_bad_flag_value_in_parser_means_off(flag, value):
    """Неверное значение бот не пропустит при старте; парсер без load_settings() с ним разбирает как при 0."""
    earlier = _shift(Q_OZ, -1)
    snap = _snapshot("ozon_travel", OZ_OW, earlier)

    flag("0")
    off = _canon(_parse("ozon_travel", snap, earlier))
    flag(value)
    assert _canon(_parse("ozon_travel", snap, earlier)) == off


@pytest.mark.parametrize(("text", "near", "expected"), [
    ("1 декабря", D(2026, 12, 1), D(2026, 12, 1)),
    ("2 января", D(2026, 12, 31), D(2027, 1, 2)),
    ("31 декабря", D(2027, 1, 1), D(2026, 12, 31)),
    ("20\xa0ноября", D(2026, 11, 20), D(2026, 11, 20)),
])
def test_page_day_month_gets_year_nearest_to_query(text, near, expected):
    """Год на странице не пишут: год запроса, через Новый год — соседний (правило City Travel)."""
    from avia.parsers.page_dates import ru_day_month

    day, month = text.split()
    assert ru_day_month(day, month, near) == expected


# --- Три пути разбора при одном значении флага --------------------------------------------------------------

THREE_PATHS = [
    ("ozon_travel", OZ_OW, Q_OZ),
    ("ozon_travel", OZ_RT, Q_OZ_RT),
    ("ozon_travel", OZ_T1, Q_OZ),
    ("yandex_travel", YA_T, Q_YA),
    ("yandex_travel", YA_TRT, Q_YA_RT),
    ("aviasales", "results_mow_ala.json", _q("MOW", "ALA", D(2026, 12, 10))),
]


@pytest.mark.parametrize("shift", [0, -1], ids=["right_date", "query_day_earlier"])
@pytest.mark.parametrize("value", ["0", "1"])
@pytest.mark.parametrize(("site", "name", "q"), THREE_PATHS, ids=[f"{s}/{Path(n).name}" for s, n, _ in THREE_PATHS])
def test_three_parse_paths_agree(flag, monkeypatch, tmp_path, site, name, q, value, shift):
    """Основной путь (_process_snapshot), быстрый (_quick_parse_offers) и phone_check — одни и те же офферы."""
    q = _shift(q, shift)
    snap = _snapshot(site, name, q)
    flag(value)

    async def fake_fetch(*args: Any, **kwargs: Any) -> tuple[Snapshot, bool]:
        return snap, True

    async def offline_extra(site_cfg: SiteConfig, query: Query) -> dict[str, str] | None:
        return _extra(site_cfg.name, query)

    monkeypatch.setattr(phone_check, "fetch_page_snapshot", fake_fetch)
    monkeypatch.setattr(phone_check, "resolve_extra", offline_extra)

    main = _pipe(site, snap, q, tmp_path)
    quick = _quick_parse_offers(SITES[site], snap, q)
    check = asyncio.run(phone_check.run_site_pass(_settings(tmp_path, site), SITES[site], q, "dev1", 1))

    assert sorted(o.offer_id for o in main) == sorted(o.offer_id for o in quick)
    assert check.offers_count == len(main)
    assert check.min_price == (min(o.price for o in main) if main else None)
    blind_site = site in ("ozon_travel", "yandex_travel") and not name.endswith("_mow_ala.json")
    if shift == 0 or (value == "0" and blind_site):
        assert main  # дата совпала (или флаг выключен у слепого сайта) — офферы есть
    else:
        assert main == []  # дата страницы ≠ запросу — отброшены всеми тремя путями


# --- Ссылки ------------------------------------------------------------------------------------------------

def _qs(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).items()}


def _link_problem(site: str, url: str | None, q: Query) -> str | None:
    """Ссылка оффера ведёт на билет или на выдачу этого маршрута и этих дат (формат сайта); иначе — что не так."""
    if not url:
        return "нет ссылки"
    back = q.return_date
    if site == "aviasales":  # выдача: /search/MOW1012ALA1 (туда-обратно: KUF1612EVN20121)
        want = f"/search/{q.origin}{q.depart:%d%m}{q.destination}{back:%d%m}" if back else \
            f"/search/{q.origin}{q.depart:%d%m}{q.destination}"
        return None if url.endswith(f"{want}{q.adults}") else f"не {want}{q.adults}"
    if site == "kupibilet":  # выдача + ticket=<hash> (ссылку на билет строит pipeline)
        parts = [f"iatax%3A{q.origin}_{q.depart.isoformat()}", f"iatax%3A{q.destination}&" if not back else
                 f"iatax%3A{q.destination}_{back.isoformat()}", f"adult={q.adults}&", "&ticket="]
        missing = [p for p in parts if p not in url]
        return f"нет {missing}" if missing else None
    if site == "ozon_travel":  # карточка: modal с flightNumbers, dates=, Dlts=; маршрут — routes= или в backToSerp
        if "aviaChooseTariffWithFlightDetails" not in url:  # текстовый разбор: ссылки нет, выдача из snap.url
            want = f"dates=d{q.depart.isoformat()}" + (f"d{back.isoformat()}" if back else "")
            route = (q.origin + q.destination + (q.destination + q.origin if back else "")).upper()
            ok = f"{want}&" in url and f"route={route}" in url and f"Dlts={q.adults}&" in url
            return None if ok else f"выдача без {want}/{route}"
        args = _qs(url)
        dates = f"d{q.depart.isoformat()}" + (f"d{back.isoformat()}" if back else "")
        serp = base64.b64decode(urllib.parse.unquote(args.get("backToSerp", ""))).decode()
        route = (q.origin + q.destination + (q.destination + q.origin if back else "")).lower()
        problems = [k for k, ok in (("dates", args.get("dates") == dates), ("Dlts", args.get("Dlts") == str(q.adults)),
                                    ("flightNumbers", bool(args.get("flightNumbers"))),
                                    ("route", args.get("routes", route) == route and f"route={route}&" in serp))
                    if not ok]
        return f"не так: {problems}" if problems else None
    if site == "ttravel":  # выдача: /one-way/KUF-MOW/12-10/?adults=1 или /multi-way/KUF-SVO/12-10/SVO-KUF/12-17/
        want = f"/{q.origin}-{q.destination}/{q.depart:%m-%d}/" + (
            f"{q.destination}-{q.origin}/{back:%m-%d}/" if back else "")
        return None if want in url and f"adults={q.adults}&" in url else f"нет {want}"
    if site == "tutu":  # билет: pinLink с route[i]=<id>-<ddmmyyyy>-<id>, travelers=, pin=
        o, d = TUTU_IDS[q.origin], TUTU_IDS[q.destination]
        parts = [f"route[0]={o}-{q.depart:%d%m%Y}-{d}", f"travelers={q.adults}&", "pin="] + (
            [f"route[1]={d}-{back:%d%m%Y}-{o}"] if back else [])
        missing = [p for p in parts if p not in url]
        return f"нет {missing}" if missing else None
    if site == "yandex_travel":  # выдача: fromId/toId (id Яндекса), when=, return_date=, adult_seats=
        args = _qs(url)
        ok = (args.get("fromId") == city_id(q.origin) and args.get("toId") == city_id(q.destination)
              and args.get("when") == q.depart.isoformat() and args.get("adult_seats") == str(q.adults)
              and args.get("return_date") == (back.isoformat() if back else None))
        return None if ok else f"не тот маршрут или дата: {url}"
    return f"сайт {site} не разобран"


@pytest.mark.parametrize("value", ["0", "1"])
@pytest.mark.parametrize(("site", "name", "q"), CASES, ids=CASE_IDS)
def test_offer_links_match_route_and_dates(flag, tmp_path, site, name, q, value):
    """Ссылка каждого оффера после _process_snapshot — на билет или на выдачу этого маршрута и дат запроса."""
    flag(value)
    offers = _pipe(site, _snapshot(site, name, q), q, tmp_path)

    assert offers
    problems = {o.url: _link_problem(site, o.url, q) for o in offers}
    assert {u: p for u, p in problems.items() if p} == {}


# --- Флаг выключен: на всех снимках как на базе a1fbd8b, байт в байт ---------------------------------------------

def flag0_entries(tmp_path: Path) -> dict[str, dict[str, str]]:
    """Вывод парсера и _process_snapshot на каждом снимке: запрос на дату снимка и на день позже."""
    out: dict[str, dict[str, str]] = {}
    for site, name, q in CASES:
        for qq in (q, _shift(q, 1)):
            snap = _snapshot(site, name, qq)
            key = f"{site}/{Path(name).name}|{qq.origin}-{qq.destination}|{qq.depart}|{qq.return_date}|{qq.adults}"
            out[key] = {"raw": _canon(_parse(site, snap, qq), legacy=True),
                        "pipe": _pipe_canon(site, snap, qq, tmp_path, legacy=True)}
    return out


def flag0_digests(tmp_path: Path) -> dict[str, dict[str, str]]:
    return {key: {part: hashlib.sha256(text.encode("utf-8")).hexdigest() for part, text in parts.items()}
            for key, parts in flag0_entries(tmp_path).items()}


@pytest.mark.parametrize("value", [None, "", "0"], ids=["unset", "empty", "zero"])
def test_flag_off_matches_base_on_all_fixtures(flag, tmp_path, value):
    """Эталон снят на a1fbd8b до правок src (tests/offer_date_from_page_flag0.json): 27 снимков × 2 запроса."""
    flag(value)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))

    digests = flag0_digests(tmp_path)

    assert len(digests) == 2 * len(CASES) == len(golden)
    assert {k: v for k, v in digests.items() if golden.get(k) != v} == {}
