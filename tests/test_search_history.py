"""Возврат к параметрам поездки без старых цен и без автоматического поиска."""

import sqlite3
from dataclasses import replace
from datetime import date, timedelta

import pytest

from avia.config import Settings
from avia.criteria import SearchCriteria
from avia.dialog import Dialog, Reply, SearchRequest, Step
from avia.models import Query, SiteResult
from avia.store import ResultStore
from avia.subscriptions import SubscriptionStore
from tests.test_bot_flow import RecordingBot

TODAY = date(2027, 1, 21)
TRIP = Query("KUF", "EVN", TODAY, 2, "EUR", date(2027, 1, 28))
FILTERS = SearchCriteria(1, 8, frozenset({"night", "day"}), frozenset({"morning"}), 500)


@pytest.fixture
def dialog(tmp_path):
    subs = SubscriptionStore(tmp_path / "subscriptions.sqlite")
    subs.remember_search(11, TRIP, "without", FILTERS)
    return Dialog(subs=subs, today=lambda: TODAY)


def button(reply, text):
    return next(data for row in reply.keyboard for label, data in row if text in label)


def test_round_trip_restores_confirmation_and_edits_are_a_draft(dialog):
    history, = dialog.on_text(11, "/history")
    entry = button(history, "Самара ⇄ Ереван · 21–28 янв")
    summary, = dialog.on_callback(11, entry)
    assert dialog.sessions[11].step == Step.BAGGAGE
    assert "21 янв 2027" in summary.text and "28 янв 2027" in summary.text
    assert "без багажа" in summary.text and "баланс" in summary.text
    first = dialog.sessions[11].dialog_id
    dialog.on_callback(11, f"adv:{first}:reset")
    dialog.on_callback(11, f"pax:{first}:4")
    history, = dialog.on_callback(11, button(summary, "К истории"))
    summary, = dialog.on_callback(11, button(history, "Ереван"))
    assert dialog.sessions[11].dialog_id != first
    request, = dialog.on_callback(11, button(summary, "Найти билеты"))
    assert request == SearchRequest(TRIP, "without", FILTERS)


def test_next_year_keeps_recognizable_cities_and_dates(dialog):
    dialog.today = lambda: date(2026, 12, 23)
    history, = dialog.on_text(11, "/history")
    assert button(history, "Самара ⇄ Ереван · 21–28 янв 2027 ×2")


def test_change_dates_from_history_and_remove_old_return(dialog):
    history, = dialog.on_text(11, "/history")
    summary, = dialog.on_callback(11, button(history, "Ереван"))
    prompt, = dialog.on_callback(11, button(summary, "Изменить даты"))
    restored, = dialog.on_callback(11, button(prompt, "К параметрам"))
    assert restored.text == summary.text
    dialog.on_callback(11, button(restored, "Изменить даты"))
    trip, = dialog.on_text(11, "01.02")
    assert "Обратно 28 янв" not in str(trip.keyboard)
    summary, = dialog.on_callback(11, button(trip, "Только туда"))
    request, = dialog.on_callback(11, button(summary, "Найти билеты"))
    assert request == SearchRequest(replace(TRIP, depart=date(2027, 2, 1), return_date=None), "without", FILTERS)


@pytest.mark.parametrize("overnight", [False, True])
def test_expired_departure_keeps_conditions_and_valid_return(dialog, overnight):
    history, = dialog.on_callback(11, "menu:history")
    if overnight:
        ready, = dialog.on_callback(11, button(history, "Ереван"))
        action = button(ready, "Найти билеты")
    dialog.today = lambda: TODAY + timedelta(days=1)
    if not overnight:
        history, = dialog.on_text(11, "/history")
        assert "↻" in history.text
        action = button(history, "↻ Самара")
    prompt, = dialog.on_callback(11, action)
    assert "уже прошла" in prompt.text and "Самара" in prompt.text
    assert dialog.sessions[11].step == Step.DATE
    trip, = dialog.on_text(11, "23.01")
    summary, = dialog.on_callback(11, button(trip, "Обратно 28 янв"))
    request, = dialog.on_callback(11, button(summary, "Найти билеты"))
    assert request == SearchRequest(replace(TRIP, depart=date(2027, 1, 23)), "without", FILTERS)


def test_second_page_and_stale_buttons_never_open_a_different_trip(dialog):
    for i in range(1, 6):
        q = replace(TRIP, depart=TODAY + timedelta(days=i))
        dialog.subs.remember_search(11, q, "with", FILTERS)
    first, = dialog.on_text(11, "/history")
    assert len([row for row in first.keyboard if "recent:open" in row[0][1]]) == 5
    second, = dialog.on_callback(11, button(first, "Раньше"))
    entry = button(second, "21–28 янв")
    summary, = dialog.on_callback(11, entry)
    returned, = dialog.on_callback(11, button(summary, "К истории"))
    assert returned.keyboard == second.keyboard
    dialog.subs.remember_search(11, TRIP, "any", SearchCriteria())
    stale, = dialog.on_callback(11, entry)
    assert "нет в истории" in stale.text
    assert dialog.sessions[11].step == Step.MENU
    assert all(len(data.encode()) <= 64 for p in (first, second, summary) for row in p.keyboard for _, data in row)


def test_old_clear_confirmations_cannot_erase_history(dialog):
    listing, = dialog.on_text(11, "/history")
    confirmation, = dialog.on_callback(11, button(listing, "Очистить историю"))
    clear = button(confirmation, "Да, очистить")
    dialog.subs.remember_search(12, TRIP, "with", FILTERS)
    dialog.on_callback(12, clear)
    dialog.on_callback(11, button(confirmation, "Отмена"))
    dialog.on_callback(11, clear)
    assert len(dialog.subs.recent_searches(11)) == len(dialog.subs.recent_searches(12)) == 1


def test_final_board_does_not_restore_history_cleared_after_early_board(dialog):
    results = [SiteResult("test", True, [])]
    dialog.store.put(23, TRIP, results, "with", [], criteria=FILTERS, result_id="first")
    entry, = dialog.subs.recent_searches(23)
    dialog.subs.clear_searches(23, entry.id)
    dialog.store.put(23, TRIP, results, "with", [], criteria=FILTERS, result_id="first")
    assert not dialog.subs.recent_searches(23)
    dialog.store.put(23, TRIP, results, "with", [], criteria=FILTERS, result_id="second")
    new, = dialog.subs.recent_searches(23)
    assert new.id != entry.id and new.query == TRIP and new.criteria == FILTERS


def test_history_write_failure_does_not_break_results(dialog, monkeypatch):
    def failed(*args):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dialog.store, "on_search", failed)
    snapshot = dialog.store.put(23, TRIP, [], "with", [], criteria=FILTERS, result_id="first")
    assert dialog.store.get(23) is snapshot
    assert dialog.store.parameters(23, "first") == (TRIP, "with", FILTERS)


@pytest.mark.parametrize("view", ["compact", "full"])
def test_empty_result_edit_keeps_own_parameters_after_snapshot_expires(dialog, view):
    now = 100
    dialog.store = ResultStore(ttl=60, clock=lambda: now)
    dialog.store.put(11, TRIP, [SiteResult("test", True, [])], "with", [], criteria=FILTERS,
                     view=view, result_id="old", dropped_baggage=2)
    listing, = dialog.on_callback(11, "list:old")
    edit = button(listing, "Изменить фильтры")
    assert "устарели" in dialog.on_callback(12, edit)[0].text
    now += 61
    filters, = dialog.on_callback(11, edit)
    assert "с багажом" in filters.text and "Самара" in filters.text
    assert dialog.sessions[11].return_result_id is None
    summary, = dialog.on_callback(11, button(filters, "Готово"))
    request, = dialog.on_callback(11, button(summary, "Найти билеты"))
    assert request == SearchRequest(TRIP, "with", FILTERS)
    dialog.today = lambda: TODAY + timedelta(days=1)
    prompt, = dialog.on_callback(11, edit)
    assert "уже прошла" in prompt.text and dialog.sessions[11].step == Step.DATE


@pytest.mark.asyncio
async def test_history_does_not_spend_quota_or_save_refused_searches(tmp_path, monkeypatch):
    queries = []

    async def search(query, settings, **kwargs):
        queries.append(query)
        return [SiteResult("test", True, [])]

    monkeypatch.setattr("avia.bot.search", search)
    bot = RecordingBot(Settings(sites=[], tg_token="dummy", tg_open=True, storage_dir=tmp_path,
                                cloud_cards=False, daily_search_limit=1))
    bot.dialog.today = lambda: TODAY
    msg = {"chat": {"id": 11, "type": "private"}, "from": {"id": 11}}
    try:
        await bot.handle({**msg, "text": "/price KUF EVN 21.01"})
        stored = bot.subs.recent_searches(11)
        assert [item.query for item in stored] == queries == [Query("KUF", "EVN", TODAY)]
        await bot.handle({**msg, "text": "/history"})
        assert bot.users.get(11).total_searches == 1
        await bot.handle_callback({"message": msg, "from": msg["from"], "id": "test",
                                   "data": f"recent:open:{stored[0].id}"})
        assert bot.dialog.sessions[11].step == Step.BAGGAGE
        assert len(queries) == 1
        previous = bot.dialog.sessions[11].dialog_id
        confirm = {"message": msg, "from": msg["from"], "id": "search", "data": f"search:{previous}"}
        await bot.handle_callback(confirm)
        assert bot.dialog.sessions[11].step == Step.DONE
        await bot.handle_callback(confirm)
        assert bot.dialog.sessions[11].dialog_id != previous and bot.dialog.sessions[11].step == Step.BAGGAGE
        await bot.handle({**msg, "text": "/price LED AER 22.01"})
        assert bot.subs.recent_searches(11) == stored and len(queries) == 1
    finally:
        await bot.http.aclose()


def test_sqlite_error_shows_retry_without_losing_current_dialog(dialog, monkeypatch):
    def unavailable(user):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dialog.subs, "recent_searches", unavailable)
    dialog.on_callback(11, "menu:go")
    failed, = dialog.on_text(11, "/history")
    assert isinstance(failed, Reply) and button(failed, "История поиска") == "menu:history"
    assert dialog.sessions[11].step == Step.ORIGIN
