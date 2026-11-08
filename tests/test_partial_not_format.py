"""Незавершённая выдача без офферов — не «формат выдачи мог измениться» (флаг PARTIAL_NOT_FORMAT).

Снимки yandex синтетические: форма — как у свежих снимков yandex_travel_empty на проде
(cont не null, опрошено 6 из 20 партнёров, fares пустой, страница ~1 КБ).
"""
from __future__ import annotations

from dataclasses import replace
from datetime import date
import json
from pathlib import Path

import pytest

from avia import pipeline
from avia.collector import Snapshot
from avia.config import Settings, SiteConfig, load_settings
from avia.guard import SearchGuard
from avia.models import Query
from avia.parsers import PARSERS
from avia.parsers.yandex_travel import results_complete, results_pending
from avia.pipeline import ParserEmptyError, _process_snapshot, search
from avia.speed import reset_speed_tables

FIXTURES = Path(__file__).parent / "fixtures" / "yandex_travel"
API_URL = "https://travel.yandex.ru/api/avia/search/results?qid=test_qid&cont=0"
PAGE_URL = "https://travel.yandex.ru/avia/search/result/?fromId=c213&toId=c22177&when=2026-12-12"
FORMAT_ERROR = "формат выдачи мог измениться, 0 вариантов при непустой странице"
PARTIAL_ERROR = "неполная выдача без офферов"
# Страница ещё грузится: ~1 КБ текста без билетов
LOADING_TEXT = ("Яндекс Путешествия. Авиабилеты Москва — Алматы. Ищем лучшие цены, подождите. " * 14)[:1024]
QUERY = Query("MOW", "ALA", date(2026, 12, 12))


@pytest.fixture(autouse=True)
def _reset_speeds():
    reset_speed_tables()
    yield
    reset_speed_tables()


def _chunk(cont, current: int, total: int) -> str:
    """Порция /api/avia/search/results без тарифов."""
    return json.dumps(
        {
            "reference": {"flights": [], "companies": [], "aviaCompanies": [], "companyTariffs": [], "stations": []},
            "variants": {"fares": []},
            "cont": cont,
            "progress": {"current": current, "all": total},
            "status": "ok",
        },
        ensure_ascii=False,
    )


def pending_snapshot() -> Snapshot:
    """Как 6 из 8 свежих снимков yandex: cont не null, 6/20 партнёров, рейсов 0, ~1 КБ текста."""
    return Snapshot(url=PAGE_URL, text=LOADING_TEXT, json_payloads=[(API_URL, _chunk(1, 6, 20))])


def complete_empty_snapshot() -> Snapshot:
    """Выдача завершена (cont null, 20/20), рейсов 0 — настоящий повод для снимка."""
    return Snapshot(url=PAGE_URL, text=LOADING_TEXT, json_payloads=[(API_URL, _chunk(None, 20, 20))])


def complete_after_chunks_snapshot() -> Snapshot:
    """Как настоящая завершённая выдача: ранние порции с cont не null и последняя с cont null, рейсов 0."""
    return Snapshot(
        url=PAGE_URL,
        text=LOADING_TEXT,
        json_payloads=[(API_URL, _chunk(1, 6, 20)), (API_URL.replace("cont=0", "cont=1"), _chunk(None, 20, 20))],
    )


GARBAGE_FINAL_CHUNKS = {
    "not_json": "<html>502</html>",
    "renamed_keys": json.dumps({"data": {"items": [], "next": None}}),
    "status_error": json.dumps({"status": "error", "variants": {"fares": []}, "cont": None}),
}


def early_then_garbage_snapshot(final_body: str) -> Snapshot:
    """Ранняя порция (cont 1, 6/20), а последняя порция — в незнакомом виде: так выглядит смена формата."""
    return Snapshot(
        url=PAGE_URL,
        text=LOADING_TEXT,
        json_payloads=[(API_URL, _chunk(1, 6, 20)), (API_URL.replace("cont=0", "cont=1"), final_body)],
    )


def error_page_snapshot() -> Snapshot:
    """Страница ошибки Яндекса: 492 символа, без JSON (2 из 8 свежих снимков)."""
    text = ("Ошибка. Что-то пошло не так, попробуйте обновить страницу. " * 9)[:492]
    return Snapshot(url=PAGE_URL, text=text, json_payloads=[])


def yandex_site() -> SiteConfig:
    return SiteConfig("yandex_travel", "https://travel.yandex.ru/{origin}", parser="yandex_travel")


def _settings(tmp_path: Path, flag: bool, **kw) -> Settings:
    return Settings(sites=[yandex_site()], debug_dir=tmp_path / "debug", storage_dir=tmp_path, partial_not_format=flag, **kw)


def _debug_files(tmp_path: Path) -> list[Path]:
    d = tmp_path / "debug"
    return sorted(d.iterdir()) if d.exists() else []


# --- признак «выдача ещё грузится» у парсера yandex ----------------------------------------


def test_results_pending_yandex():
    """results_pending: True только при явном признаке незавершённой выдачи."""
    assert results_pending(pending_snapshot()) is True
    assert results_pending(complete_empty_snapshot()) is False
    # последняя порция пришла — ранние порции с cont не null уже не признак
    assert results_pending(complete_after_chunks_snapshot()) is False
    assert results_pending(error_page_snapshot()) is False
    assert results_pending(None) is False
    # опрос партнёров не закончен, cont уже null
    assert results_pending(Snapshot(url=PAGE_URL, text="", json_payloads=[(API_URL, _chunk(None, 6, 20))])) is True
    # только текст страницы «Опрашиваем партнёров: 6 из 20»
    assert results_pending(Snapshot(url=PAGE_URL, text="Опрашиваем партнёров: 6 из 20", json_payloads=[])) is True
    assert results_pending(Snapshot(url=PAGE_URL, text="Опрашиваем партнёров: 20 из 20", json_payloads=[])) is False
    # чужой адрес и битый JSON — не признак
    assert results_pending(Snapshot(url=PAGE_URL, text="", json_payloads=[("https://x.test/other", _chunk(1, 6, 20))])) is False
    assert results_pending(Snapshot(url=PAGE_URL, text="", json_payloads=[(API_URL, "{битый")])) is False
    # капча — не выдача
    assert results_pending(Snapshot(url=PAGE_URL, text=LOADING_TEXT, json_payloads=[(API_URL, _chunk(1, 6, 20))], blocked=True)) is False


def test_synthetic_snapshots_match_parser_verdicts():
    """Синтетические снимки: парсер даёт 0 офферов, results_complete — как на проде."""
    parser = PARSERS["yandex_travel"]
    assert len(parser(pending_snapshot(), QUERY)) == 0
    assert results_complete(pending_snapshot()) is False
    assert len(parser(complete_empty_snapshot(), QUERY)) == 0
    assert results_complete(complete_empty_snapshot()) is True
    assert len(LOADING_TEXT) == 1024


# --- _process_snapshot ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_on_partial_is_not_format_and_no_snapshot(tmp_path):
    """Флаг 1, выдача не готова и 0 рейсов → «неполная выдача без офферов», файла в debug/ нет."""
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), pending_snapshot(), QUERY, _settings(tmp_path, True))
    assert str(ei.value) == PARTIAL_ERROR
    assert ei.value.message == PARTIAL_ERROR
    assert ei.value.snapshot_path is None
    assert ei.value.page_url == PAGE_URL
    assert _debug_files(tmp_path) == []


@pytest.mark.asyncio
async def test_flag_off_partial_keeps_format_error_and_snapshot(tmp_path):
    """Флаг 0 — как сейчас: «формат выдачи мог измениться» и снимок в debug/."""
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), pending_snapshot(), QUERY, _settings(tmp_path, False))
    assert str(ei.value) == FORMAT_ERROR
    files = _debug_files(tmp_path)
    assert len(files) == 1 and files[0].name.startswith("yandex_travel_empty_")
    assert ei.value.snapshot_path == files[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [False, True])
async def test_complete_zero_flights_is_format_with_snapshot(tmp_path, flag):
    """Выдача завершена (cont null, 20/20), рейсов 0 → при любом флаге «формат изменился» со снимком."""
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), complete_empty_snapshot(), QUERY, _settings(tmp_path, flag))
    assert str(ei.value) == FORMAT_ERROR
    files = _debug_files(tmp_path)
    assert len(files) == 1 and files[0].name.startswith("yandex_travel_empty_")
    saved = json.loads(files[0].read_text(encoding="utf-8"))
    assert saved["url"] == PAGE_URL


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [False, True])
async def test_complete_after_earlier_chunks_is_format_with_snapshot(tmp_path, flag):
    """Завершённая выдача из нескольких порций (ранние с cont не null), рейсов 0 → «формат изменился» со снимком."""
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), complete_after_chunks_snapshot(), QUERY, _settings(tmp_path, flag))
    assert str(ei.value) == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1


@pytest.mark.parametrize("kind", sorted(GARBAGE_FINAL_CHUNKS))
def test_results_pending_false_when_last_chunk_unrecognised(kind):
    """Последняя порция выдачи не распознана — это не «грузится», даже если раньше была порция с cont 1."""
    assert results_pending(early_then_garbage_snapshot(GARBAGE_FINAL_CHUNKS[kind])) is False


def test_results_pending_garbage_last_chunk_beats_page_text():
    """Текст «Опрашиваем партнёров: 6 из 20», но последняя порция не распознана — не «грузится»."""
    snap = early_then_garbage_snapshot(GARBAGE_FINAL_CHUNKS["renamed_keys"])
    snap = Snapshot(url=snap.url, text="Опрашиваем партнёров: 6 из 20. " + LOADING_TEXT, json_payloads=snap.json_payloads)
    assert results_pending(snap) is False


def test_results_pending_false_when_final_chunk_came_before_late_repeat():
    """Завершающая порция уже была, а последней пришёл повтор ранней (cont 1) — выдача готова, не «грузится»."""
    snap = Snapshot(
        url=PAGE_URL,
        text=LOADING_TEXT,
        json_payloads=[(API_URL, _chunk(None, 20, 20)), (API_URL.replace("cont=0", "cont=1"), _chunk(1, 6, 20))],
    )
    assert results_complete(snap) is True
    assert results_pending(snap) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(GARBAGE_FINAL_CHUNKS))
async def test_flag_on_unrecognised_last_chunk_is_format_with_snapshot(tmp_path, kind):
    """Флаг 1, ранняя порция и нераспознанная последняя → «формат изменился» со снимком (смена формата не прячется)."""
    snap = early_then_garbage_snapshot(GARBAGE_FINAL_CHUNKS[kind])
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), snap, QUERY, _settings(tmp_path, True))
    assert str(ei.value) == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [False, True])
async def test_error_page_without_json_stays_format(tmp_path, flag):
    """Страница ошибки без JSON (results_complete тоже False): признака «грузится» нет — снимок, как сейчас."""
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(yandex_site(), error_page_snapshot(), QUERY, _settings(tmp_path, flag))
    assert str(ei.value) == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1


@pytest.mark.asyncio
async def test_parser_without_pending_signal_stays_format(tmp_path, monkeypatch):
    """Парсер с results_complete = False, но без results_pending: флаг 1 его не трогает — снимок, как сейчас."""

    def empty_parser(snap, q):
        return []

    empty_parser.results_complete = lambda snap: False
    monkeypatch.setitem(PARSERS, "empty_incomplete", empty_parser)
    site = SiteConfig("other_site", "https://other.test/{origin}", parser="empty_incomplete")
    settings = Settings(sites=[site], debug_dir=tmp_path / "debug", storage_dir=tmp_path, partial_not_format=True)
    snap = Snapshot(url="https://other.test/r", text=LOADING_TEXT, json_payloads=[])
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(site, snap, QUERY, settings)
    assert str(ei.value) == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1


@pytest.mark.asyncio
async def test_pending_without_incomplete_verdict_stays_format(tmp_path, monkeypatch):
    """Флаг 1: «грузится» без вердикта results_complete == False не считается — нужны оба, иначе снимок."""

    def empty_parser(snap, q):
        return []

    empty_parser.results_complete = lambda snap: True
    empty_parser.results_pending = lambda snap: True
    monkeypatch.setitem(PARSERS, "empty_complete_pending", empty_parser)
    site = SiteConfig("other_site", "https://other.test/{origin}", parser="empty_complete_pending")
    settings = Settings(sites=[site], debug_dir=tmp_path / "debug", storage_dir=tmp_path, partial_not_format=True)
    snap = Snapshot(url="https://other.test/r", text=LOADING_TEXT, json_payloads=[])
    with pytest.raises(ParserEmptyError) as ei:
        await _process_snapshot(site, snap, QUERY, settings)
    assert str(ei.value) == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1


@pytest.mark.asyncio
async def test_flag_on_short_page_rule_unchanged(tmp_path):
    """Короткая страница (≤ 200 символов) — правило SHORT_PAGE_FAIL не меняется: без него 0 офферов, без ошибки."""
    snap = Snapshot(url=PAGE_URL, text="Опрашиваем партнёров: 6 из 20", json_payloads=[(API_URL, _chunk(1, 6, 20))])
    offers, _url, partial = await _process_snapshot(yandex_site(), snap, QUERY, _settings(tmp_path, True))
    assert offers == [] and partial is True
    assert _debug_files(tmp_path) == []


def test_flag_from_env(monkeypatch):
    """PARTIAL_NOT_FORMAT: по умолчанию 0, «1» включает."""
    monkeypatch.delenv("PARTIAL_NOT_FORMAT", raising=False)
    assert load_settings().partial_not_format is False
    monkeypatch.setenv("PARTIAL_NOT_FORMAT", "1")
    assert load_settings().partial_not_format is True
    monkeypatch.setenv("PARTIAL_NOT_FORMAT", "0")
    assert load_settings().partial_not_format is False


# --- живой поиск: повтор на следующем телефоне остаётся ------------------------------------


def _live_settings(tmp_path: Path, flag: bool, phones: str) -> tuple[Settings, SiteConfig]:
    base = next(s for s in load_settings().sites if s.name == "yandex_travel")
    site = replace(base, phone=phones, phone_wait_seconds=10)
    settings = Settings(
        sites=[site],
        tg_token="dummy",
        droidhub_url="http://fake-droidhub",
        droidhub_token="dummy_token",
        storage_dir=tmp_path,
        debug_dir=tmp_path / "debug",
        live_safety_seconds=90.0,
        phone_wake_seconds=2.0,
        speed_routing=False,
        partial_not_format=flag,
    )
    return settings, site


def _install_fakes(monkeypatch, by_device: dict[str, Snapshot]):
    """Телефоны подменены; считаем сборы, вызовы _can_retry_on_phone и записи попыток."""
    seen = {"fetch": [], "retry_checks": [], "attempts": []}

    async def fake_fetch_any(settings, candidates, url, **kwargs):
        dev = candidates[0]
        seen["fetch"].append(dev)
        st = kwargs.get("stats")
        if st is not None:
            st["device"] = dev
            st["fetch_seconds"] = 1.0
        return by_device[dev], True

    real_can_retry = pipeline._can_retry_on_phone

    def spy_can_retry(*args, **kwargs):
        res = real_can_retry(*args, **kwargs)
        seen["retry_checks"].append(res)
        return res

    real_record = pipeline._record_attempt_nowait

    def spy_record(**kwargs):
        seen["attempts"].append((kwargs.get("device"), kwargs.get("outcome")))
        return real_record(**kwargs)

    monkeypatch.setattr("avia.pipeline.fetch_page_snapshot_any", fake_fetch_any)
    monkeypatch.setattr("avia.pipeline._can_retry_on_phone", spy_can_retry)
    monkeypatch.setattr("avia.pipeline._record_attempt_nowait", spy_record)
    return seen


def _final_snapshot() -> Snapshot:
    body = (FIXTURES / "results_cont_last_mow_ala.json").read_text(encoding="utf-8")
    return Snapshot(url=PAGE_URL, text="Яндекс Путешествия", json_payloads=[(API_URL, body)])


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [False, True])
async def test_live_partial_retries_on_next_phone(tmp_path, monkeypatch, flag):
    """Живой поиск: первый телефон — незавершённая выдача без рейсов, второй — билеты.

    При любом флаге повтор на втором телефоне идёт (через _can_retry_on_phone), попытка
    первого телефона записывается как empty, снимков в debug/ не остаётся."""
    settings, _site = _live_settings(tmp_path, flag, "phone_a, phone_b")
    seen = _install_fakes(monkeypatch, {"phone_a": pending_snapshot(), "phone_b": _final_snapshot()})

    results = await search(QUERY, settings, guard=SearchGuard(min_interval=0.0, retry_delay=0.0))

    assert len(results) == 1
    res = results[0]
    assert res.ok is True, res.error
    assert res.offers and res.offers[0].price == 16403
    assert seen["fetch"] == ["phone_a", "phone_b"]
    assert seen["retry_checks"] == [True]
    assert seen["attempts"][0] == ("phone_a", "empty")
    assert seen["attempts"][-1][0] == "phone_b"
    assert _debug_files(tmp_path) == []


@pytest.mark.asyncio
async def test_live_partial_on_last_phone_error_text(tmp_path, monkeypatch):
    """Один телефон, выдача не готова: флаг 1 — «неполная выдача без офферов» без снимка."""
    settings, _site = _live_settings(tmp_path, True, "phone_a")
    seen = _install_fakes(monkeypatch, {"phone_a": pending_snapshot()})

    results = await search(QUERY, settings, guard=SearchGuard(min_interval=0.0, retry_delay=0.0))

    assert results[0].ok is False
    assert results[0].error == PARTIAL_ERROR
    assert seen["attempts"][0] == ("phone_a", "empty")
    assert _debug_files(tmp_path) == []


@pytest.mark.asyncio
async def test_live_partial_on_last_phone_flag_off_as_before(tmp_path, monkeypatch):
    """Тот же случай при флаге 0 — как сейчас: «формат выдачи мог измениться» и снимок остаётся."""
    settings, _site = _live_settings(tmp_path, False, "phone_a")
    _install_fakes(monkeypatch, {"phone_a": pending_snapshot()})

    results = await search(QUERY, settings, guard=SearchGuard(min_interval=0.0, retry_delay=0.0))

    assert results[0].ok is False
    assert results[0].error == FORMAT_ERROR
    assert len(_debug_files(tmp_path)) == 1
