"""Тесты парсера Яндекс Путешествий (yandex_travel)."""
from datetime import date
import json
from pathlib import Path

import pytest

from avia.collector import Snapshot
from avia.config import Settings, SiteConfig
from avia.models import Query, SiteResult
from avia.offers import filter_by_baggage
from avia.pipeline import _process_snapshot
from avia.parsers import PARSERS
from avia.parsers.yandex_travel import (
    _calculate_duration,
    _extract_time,
    parse_yandex_travel,
    results_complete,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "yandex_travel"
API_URL = "https://travel.yandex.ru/api/avia/search/results?qid=test_qid&cont=0"


def load_fixture_text(name: str) -> str:
    """Загружает содержимое тестовой фикстуры Яндекс Путешествий."""
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def make_snapshot(payloads: list[tuple[str, str]] | None = None) -> Snapshot:
    """Создает тестовый Snapshot с заданными сетевыми ответами."""
    if payloads is None:
        payloads = [(API_URL, load_fixture_text("results_cont0_mow_ala.json"))]
    return Snapshot(
        url="https://travel.yandex.ru/avia/search/result/?adult_seats=1&fromId=c213&toId=c22177&when=2026-12-12",
        text="Яндекс Путешествия поиск авиабилетов",
        json_payloads=payloads,
    )


def test_parser_registered():
    """Парсер yandex_travel должен быть зарегистрирован в реестре PARSERS."""
    assert "yandex_travel" in PARSERS
    assert PARSERS["yandex_travel"] is parse_yandex_travel
    assert getattr(parse_yandex_travel, "results_complete", None) is results_complete


def test_parse_first_fixture_cont0():
    """Проверка первой порции: 6 маршрутов, мин. цена 17672, сортировка, поля первого тарифа."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    snap = make_snapshot([(API_URL, load_fixture_text("results_cont0_mow_ala.json"))])
    offers = parse_yandex_travel(snap, q)

    assert offers.total == 6 and offers.skipped == 0
    assert len(offers) == 11

    # Цены вручную проверены по фикстуре:
    # Fare 0: N4 77 + RT 715 -> 17672
    # Fare 1: DV 1008 -> 18056 (наименьшая из предложений 18490, 18368, ..., 18056)
    # Fare 2: DV 1010 + DV 724 -> 18951
    # Fare 3: S7 2513 + S7 5501 -> 19101
    # Fare 4: S7 2503 + S7 5501 -> 19101
    # Fare 5: S7 2509 + S7 5501 -> 19101
    expected_prices = [17672, 18056, 18951, 19101, 19101, 19101, 21515, 21571, 26041, 26041, 26041]
    assert [o.price for o in offers] == expected_prices
    assert [o.price for o in offers] == sorted([o.price for o in offers])
    assert offers[0].price == 17672

    # Проверка первого (наиболее дешёвого) тарифа:
    # Рейсы: N4 77 (Nordwind) вылет 2026-12-12T22:50:00+03:00,
    # затем RT 715 прилёт 2026-12-13T18:25:00+05:00
    first = offers[0]
    assert first.price == 17672
    assert first.currency == "RUB"
    assert first.airline == "Nordwind"
    assert first.depart_time == "22:50"
    assert first.arrive_time == "18:25"
    # Длительность: 19:50 UTC (12.12) -> 13:25 UTC (13.12) = 17 часов 35 минут
    assert first.duration == "17ч 35м"
    assert first.transfers == 1
    assert first.layover_times == [["2026-12-13T03:30", "2026-12-13T15:10"]]
    assert first.baggage == "без багажа"
    assert first.site == "yandex_travel"
    assert first.url is None

    # Проверка второго тарифа (прямой рейс SCAT)
    second = offers[1]
    assert second.price == 18056
    assert second.airline == "SCAT"
    assert second.depart_time == "22:10"
    assert second.arrive_time == "04:30"
    # Длительность: 19:10 UTC -> 23:30 UTC = 4 часа 20 минут
    assert second.duration == "4ч 20м"
    assert second.transfers == 0
    assert second.baggage == "без багажа"


def test_parse_last_fixture_cont_last():
    """Проверка последней порции: 6 маршрутов, мин. цена 16403, сортировка, пересадки."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    snap = make_snapshot([(API_URL, load_fixture_text("results_cont_last_mow_ala.json"))])
    offers = parse_yandex_travel(snap, q)

    assert len(offers) == 7

    # Цены вручную по второй фикстуре:
    # Fare 0: 16403 (Nordwind + ЮВТ Аэро)
    # Fare 1: 17241 (Победа, 3 пересадки, 4 сегмента)
    # Fare 2: 17241 (Победа, 3 пересадки)
    # Fare 3: 17241 (Победа, 3 пересадки)
    # Fare 4: 17865 (SCAT, прямой)
    # Fare 5: 17981 (ЮТэйр, 3 пересадки)
    expected_prices = [16403, 17241, 17241, 17241, 17865, 17981, 20909]
    assert [o.price for o in offers] == expected_prices
    assert [o.price for o in offers] == sorted([o.price for o in offers])
    assert offers[0].price == 16403

    # Первый тариф
    first = offers[0]
    assert first.price == 16403
    assert first.currency == "RUB"
    assert first.airline == "Nordwind"
    assert first.depart_time == "22:50"
    assert first.arrive_time == "18:25"
    assert first.duration == "17ч 35м"
    assert first.transfers == 1
    assert first.baggage == "без багажа"
    assert first.site == "yandex_travel"
    assert first.url is None

    # Тариф с 3 пересадками (Победа: DP6583, WZ1034, WZ1097, IQ351)
    pobeda = offers[1]
    assert pobeda.price == 17241
    assert pobeda.airline == "Победа"
    assert pobeda.depart_time == "19:30"
    assert pobeda.arrive_time == "23:55"
    # Длительность: 16:30 UTC -> 18:55 UTC следующего дня = 26ч 25м
    assert pobeda.duration == "26ч 25м"
    assert pobeda.transfers == 3
    assert pobeda.baggage == "без багажа"


def test_parse_both_fixtures_combined():
    """При объединении порций берём минимумы отдельно с багажом и без него."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    snap = make_snapshot([
        ("https://travel.yandex.ru/api/avia/search/results?qid=test&cont=0", load_fixture_text("results_cont0_mow_ala.json")),
        ("https://travel.yandex.ru/api/avia/search/results?qid=test&cont=3", load_fixture_text("results_cont_last_mow_ala.json")),
    ])
    offers = parse_yandex_travel(snap, q)

    # Два маршрута повторяются. DV 1008 стал дешевле для обоих вариантов багажа.
    assert len(offers) == 15
    assert offers.total == 12 and offers.skipped == 0
    assert [(o.price, o.baggage) for o in offers if o.flight_numbers == ["DV 1008"]] == [
        (17865, "без багажа"), (20909, "с багажом"),
    ]
    filtered, _ = filter_by_baggage([SiteResult("yandex_travel", True, offers)], "with")
    assert [o.price for o in filtered[0].offers] == [20909, 21571, 26041, 26041, 26041]
    assert all(o.url is None for o in offers)

    # Минимальная цена во всей выборке — 16403
    assert offers[0].price == 16403
    assert [o.price for o in offers] == sorted([o.price for o in offers])
    assert all(o.currency == "RUB" for o in offers)
    assert all(o.site == "yandex_travel" for o in offers)


def test_deduplication_repeated_portion():
    """Проверка дедупликации при повторной подаче одной и той же порции."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    first_text = load_fixture_text("results_cont0_mow_ala.json")

    # Подаем первую порцию дважды (например, опрос или дубликат ответа)
    snap_dup = make_snapshot([
        (API_URL, first_text),
        (API_URL, first_text),
    ])
    offers = parse_yandex_travel(snap_dup, q)

    assert offers.total == 6 and offers.skipped == 0
    assert offers == parse_yandex_travel(make_snapshot(), q)

    # Аналогично при повторной подаче последней порции
    last_text = load_fixture_text("results_cont_last_mow_ala.json")
    snap_last_dup = make_snapshot([
        (API_URL, last_text),
        (API_URL, last_text),
    ])
    offers_last = parse_yandex_travel(snap_last_dup, q)
    assert len(offers_last) == 7
    assert offers_last.total == 6 and offers_last.skipped == 0


def test_route_deduplication_within_portion():
    """Проверка дедупликации внутри одной порции по ключу route с сохранением минимальной цены."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    data = json.loads(load_fixture_text("results_cont0_mow_ala.json"))

    # Добавляем дублирующий тариф с тем же маршрутом, что у Fare 0 (N4 77 + RT 715),
    # но с большей ценой (25000 вместо 17672). Итоговое число тарифов и цена не должны измениться.
    dup_expensive = {
        "route": data["variants"]["fares"][0]["route"],
        "prices": [{"tariff": {"value": 25000, "currency": "RUR"}}],
    }
    data["variants"]["fares"].append(dup_expensive)

    snap = make_snapshot([(API_URL, json.dumps(data))])
    offers = parse_yandex_travel(snap, q)
    assert len(offers) == 11
    assert offers[0].price == 17672

    # Теперь добавляем тот же маршрут, но с меньшей ценой (15000 вместо 17672).
    # Должно обновиться ценовое предложение для данного маршрута.
    dup_cheaper = {
        "route": data["variants"]["fares"][0]["route"],
        "prices": [{"tariff": {"value": 15000, "currency": "RUR"}}],
    }
    data["variants"]["fares"].append(dup_cheaper)

    snap2 = make_snapshot([(API_URL, json.dumps(data))])
    offers2 = parse_yandex_travel(snap2, q)
    assert len(offers2) == 11
    assert offers2[0].price == 15000


def test_results_complete():
    """Проверка эмпирического признака полноты выдачи (results_complete)."""
    text0 = load_fixture_text("results_cont0_mow_ala.json")
    text_last = load_fixture_text("results_cont_last_mow_ala.json")

    # None / пустой снимок -> False
    assert results_complete(None) is False
    assert results_complete(Snapshot("https://travel.yandex.ru", "", [])) is False

    # Неподходящий URL -> False
    snap_other = make_snapshot([("https://travel.yandex.ru/api/other/endpoint", text_last)])
    assert results_complete(snap_other) is False

    # Пустой словарь JSON или ответ с ошибкой не должны считаться завершённой выдачей
    snap_empty = make_snapshot([(API_URL, "{}")])
    assert results_complete(snap_empty) is False

    snap_err = make_snapshot([(API_URL, json.dumps({"status": "error", "error": "rate_limit"}))])
    assert results_complete(snap_err) is False

    snap_err_wrapped = make_snapshot([(API_URL, json.dumps({"data": {"status": "error"}}))])
    assert results_complete(snap_err_wrapped) is False

    # Первая порция (cont=1, progress 4/20) -> False
    snap_first = make_snapshot([(API_URL, text0)])
    assert results_complete(snap_first) is False
    assert parse_yandex_travel.results_complete(snap_first) is False

    # Последняя порция (cont=null, progress 20/20) -> True
    snap_last = make_snapshot([(API_URL, text_last)])
    assert results_complete(snap_last) is True
    assert parse_yandex_travel.results_complete(snap_last) is True

    # Обе порции вместе (наличие последней делает выдачу полной) -> True
    snap_both = make_snapshot([
        (API_URL, text0),
        (API_URL, text_last),
    ])
    assert results_complete(snap_both) is True
    assert parse_yandex_travel.results_complete(snap_both) is True

    # cont=null, но опрос не закончен (progress 10/20) -> False
    data_incomplete = json.loads(text_last)
    data_incomplete["progress"] = {"current": 10, "all": 20}
    snap_inc = make_snapshot([(API_URL, json.dumps(data_incomplete))])
    assert results_complete(snap_inc) is False

    # cont=null без блока progress (но с реальной выдачей) -> True
    data_no_prog = json.loads(text_last)
    del data_no_prog["progress"]
    snap_no_prog = make_snapshot([(API_URL, json.dumps(data_no_prog))])
    assert results_complete(snap_no_prog) is True

    # cont=null с boolean в progress -> False
    data_bool_prog = json.loads(text_last)
    data_bool_prog["progress"] = {"current": True, "all": 1}
    snap_bool_prog = make_snapshot([(API_URL, json.dumps(data_bool_prog))])
    assert results_complete(snap_bool_prog) is False


def test_malformed_and_empty_payloads():
    """Парсер не падает на пустых, битых данных, невалидных типах и битых тарифах."""
    q = Query("MOW", "ALA", date(2026, 12, 12))

    # Пустой снимок
    assert parse_yandex_travel(Snapshot("", "", []), q) == []

    # Невалидный JSON
    snap_bad = make_snapshot([(API_URL, "{broken json")])
    assert parse_yandex_travel(snap_bad, q) == []

    # JSON не-словарь
    snap_list = make_snapshot([(API_URL, json.dumps([1, 2, 3]))])
    assert parse_yandex_travel(snap_list, q) == []

    # Пустой JSON-объект
    snap_empty = make_snapshot([(API_URL, "{}")])
    assert parse_yandex_travel(snap_empty, q) == []

    # Частично поврежденный тариф и невалидные типы полей не роняют парсер
    data = json.loads(load_fixture_text("results_cont0_mow_ala.json"))

    # Добавляем различные битые тарифы (включая route: None, route: [None], route: [[None]])
    data["variants"]["fares"].append({"broken": True})
    data["variants"]["fares"].append({"route": None, "prices": None})
    data["variants"]["fares"].append({"route": [None], "prices": []})
    data["variants"]["fares"].append({"route": [[None]], "prices": []})
    data["variants"]["fares"].append({"route": 123, "prices": "not_a_list"})
    data["variants"]["fares"].append({"route": [], "prices": []})
    data["variants"]["fares"].append(None)
    data["variants"]["fares"].append("broken_string_fare")
    data["variants"]["fares"].append({
        "route": [["unknown_flight_key"], []],
        "prices": [{"tariff": {"value": 10000, "currency": "RUR"}}],
    })
    data["variants"]["fares"].append({
        "route": [["2612122210DV10082612130430"]],
        "prices": [{"tariff": {"value": None}}],
    })
    data["variants"]["fares"].append({
        "route": [["2612122210DV10082612130430"]],
        "prices": [{"tariff": {"value": True}}],
    })
    data["variants"]["fares"].append({
        "route": [["2612122210DV10082612130430"]],
        "prices": [{"tariff": {"value": "invalid_number"}}],
    })

    # Повреждаем типы справочников reference
    data["reference"]["flights"].append(None)
    data["reference"]["flights"].append(123)
    data["reference"]["companies"] = 123  # не список
    data["reference"]["aviaCompanies"] = True  # не список
    data["reference"]["companyTariffs"] = "not_a_list"

    # Нехэшируемые cont и progress
    data["cont"] = [1, 2, 3]
    data["progress"] = {"current": {}, "all": []}

    snap_corrupt = make_snapshot([(API_URL, json.dumps(data))])
    offers = parse_yandex_travel(snap_corrupt, q)
    assert len(offers) == 11


def test_wrapped_data_payload():
    """Поддержка обернутого формата ответа {'data': {...}}."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    raw_dict = json.loads(load_fixture_text("results_cont0_mow_ala.json"))
    wrapped = {"data": raw_dict}

    snap = make_snapshot([(API_URL, json.dumps(wrapped))])
    offers = parse_yandex_travel(snap, q)
    assert len(offers) == 11
    assert offers[0].price == 17672


def test_changed_prices_at_same_pagination_position_are_kept():
    """Второй ответ на тот же cont может дополнить или удешевить один из тарифов."""
    q = Query("MOW", "ALA", date(2026, 12, 12))
    data = json.loads(load_fixture_text("results_cont0_mow_ala.json"))
    data["variants"]["fares"] = [data["variants"]["fares"][1]]
    fare = data["variants"]["fares"][0]
    fare["prices"] = [{"tariff": {"value": 5000}, "baggage": [["0p0p0p"], []]}]
    first = json.dumps(data)
    fare["prices"] = [
        {"tariff": {"value": 6500}, "baggage": [["0d1dN"], []]},
        {"tariff": {"value": 7000}, "baggage": [["1p0p23p"], []]},
        {"tariff": {"value": 6000}, "baggage": [["1p1pN"], []]},
        {"tariff": {"value": 4500}, "baggage": [["invalid"], []]},
    ]
    second = json.dumps(data)
    for bodies in ((first, second), (second, first)):
        offers = parse_yandex_travel(make_snapshot([(API_URL, body) for body in bodies]), q)
        assert [(o.price, o.baggage, o.carry_on) for o in offers] == [
            (4500, None, None),
            (5000, "без багажа", "ручная кладь нет"),
            (6000, "с багажом", "ручная кладь есть"),
        ]


@pytest.mark.parametrize(("codes", "expected"), [
    (["1p1p23p", "1p1pN"], "с багажом"),
    (["1p1p23p", "0d1d10d"], "без багажа"),
    (["0p0p0p"], "без багажа"),
    (["0p0p0p", None], "без багажа"),
    ([None, "0p0p0p"], "без багажа"),
    ([None, None], None),
    (["1p1p23p"], None),
    (["1p1p23p", "1broken"], None),
    (["1p1p23p", {}], None),
])
def test_baggage_requires_all_flights(codes, expected):
    q = Query("MOW", "ALA", date(2026, 12, 12))
    data = json.loads(load_fixture_text("results_cont0_mow_ala.json"))
    data["variants"]["fares"][0]["prices"][0]["baggage"] = [codes, []]
    offers = parse_yandex_travel(make_snapshot([(API_URL, json.dumps(data))]), q)
    assert offers[0].price == 17672
    assert offers[0].baggage == expected


def test_company_tariff_fallback_checks_all_flights():
    q = Query("MOW", "ALA", date(2026, 12, 12))
    data = json.loads(load_fixture_text("results_cont0_mow_ala.json"))
    del data["variants"]["fares"][0]["prices"][0]["baggage"]
    flights = {f["key"]: f for f in data["reference"]["flights"]}
    first, second = data["variants"]["fares"][0]["route"][0]
    flights[first]["companyTariff"] = 1001
    flights[second]["companyTariff"] = 1002
    data["reference"]["companyTariffs"] = [{"id": 1001, "baggageAllowed": True}]

    def cheapest():
        return parse_yandex_travel(make_snapshot([(API_URL, json.dumps(data))]), q)[0]

    assert cheapest().baggage is None
    data["reference"]["companyTariffs"].append({"id": 1002, "baggageAllowed": False})
    assert cheapest().baggage == "без багажа"
    data["reference"]["companyTariffs"][-1]["baggageAllowed"] = True
    assert cheapest().baggage == "с багажом"

    # В JSON ключ словаря всегда строка, даже если ссылка у рейса числовая.
    data["reference"]["companyTariffs"] = {"1001": {"baggageAllowed": True}, "1002": {"baggageAllowed": True}}
    assert cheapest().baggage == "с багажом"
    data["reference"]["companyTariffs"] = {"1002": {"baggageAllowed": False}}
    assert cheapest().baggage == "без багажа"
    data["reference"]["companyTariffs"] = {}
    assert cheapest().baggage is None


@pytest.mark.asyncio
async def test_baggage_fares_keep_search_url(tmp_path):
    q = Query("MOW", "ALA", date(2026, 12, 12))
    snap = make_snapshot()
    site = SiteConfig("yandex_travel", snap.url, parser="yandex_travel")
    settings = Settings(sites=[site], storage_dir=tmp_path)
    offers, url, _ = await _process_snapshot(site, snap, q, settings)
    assert url == snap.url
    assert any(o.baggage == "с багажом" for o in offers)
    assert all(o.url == snap.url and not o.url_is_direct for o in offers)


def test_helper_functions_edge_cases():
    """Проверка вспомогательных функций _extract_time и _calculate_duration на граничных случаях."""
    # _extract_time
    assert _extract_time("2026-12-12T22:50:00") == "22:50"
    assert _extract_time("2026-12-12 18:25:00") == "18:25"
    assert _extract_time("22:50") == "22:50"
    assert _extract_time("2026-12-12") is None  # дата без времени не должна возвращать "2026-"
    assert _extract_time("invalid") is None
    assert _extract_time(None) is None
    assert _extract_time(12345) is None

    # _calculate_duration
    dep = {"local": "2026-12-12T22:50:00", "offset": 180}
    arr = {"local": "2026-12-13T18:25:00", "offset": 300}
    assert _calculate_duration(dep, arr) == "17ч 35м"

    # Boolean в offset не должен интерпретироваться как 1 или 0 минут
    dep_bool = {"local": "2026-12-12T22:50:00", "offset": True}
    assert _calculate_duration(dep_bool, arr) is None

    arr_bool = {"local": "2026-12-13T18:25:00", "offset": False}
    assert _calculate_duration(dep, arr_bool) is None

    # Невалидные типы словарей
    assert _calculate_duration("bad", arr) is None
    assert _calculate_duration(dep, "bad") is None

    # Прилёт раньше вылета
    arr_early = {"local": "2026-12-11T18:25:00", "offset": 300}
    assert _calculate_duration(dep, arr_early) is None
