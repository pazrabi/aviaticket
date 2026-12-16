from datetime import date
import sqlite3

from avia.criteria import SearchCriteria
from avia.dialog import Dialog, SearchRequest, Step, compact_keyboard, to_reply_markup
from avia.models import Offer, Query, SiteResult
from avia.store import ResultStore
from avia.subscriptions import SCHEMA, SubscriptionStore, evaluate


TODAY = date(2026, 11, 18)
DEPART = date(2026, 12, 18)


def test_old_result_can_only_repeat_its_own_search(tmp_path):
    store = ResultStore()
    subscriptions = SubscriptionStore(tmp_path / "subscriptions.sqlite")
    dialog = Dialog(store=store, subs=subscriptions, today=lambda: TODAY)
    original = Query("KUF", "EVN", DEPART, adults=2, return_date=date(2026, 12, 20))
    criteria = SearchCriteria(max_transfers=0)
    store.put(1, original, [], "with", [], criteria=criteria, result_id="original")
    store.put(1, Query("MOW", "LED", DEPART), [], "any", [], result_id="current")

    reply = dialog.on_callback(1, "track:original")[0]
    assert "Самара → Ереван" in reply.text
    assert subscriptions.count_active(1) == 0
    assert ("Проверить цены снова", "repeat:original") in reply.keyboard[0]

    repeated = dialog.on_callback(1, "repeat:original")[0]
    assert isinstance(repeated, SearchRequest)
    assert repeated.query == original
    assert repeated.baggage_mode == "with"
    assert repeated.criteria == criteria
    assert repeated.refresh
    assert "Результаты устарели" in dialog.on_callback(2, "repeat:original")[0].text


def test_date_change_keeps_the_route_and_passengers():
    store = ResultStore()
    dialog = Dialog(store=store, today=lambda: TODAY)
    query = Query("KUF", "EVN", DEPART, adults=3, return_date=date(2026, 12, 20))
    store.put(7, query, [], "any", [], result_id="result")
    dialog.on_callback(7, "dates:result")
    session = dialog.sessions[7]
    assert session.step == Step.DATE
    dialog.on_text(7, "19.12")
    dialog.on_callback(7, f"trip:{session.dialog_id}:keep")
    request, = dialog.on_callback(7, f"search:{session.dialog_id}")
    assert request.query == Query("KUF", "EVN", date(2026, 12, 19), adults=3, return_date=query.return_date)


def test_ticket_button_is_stable_if_a_faster_result_arrives():
    store = ResultStore()
    dialog = Dialog(store=store, today=lambda: TODAY)
    q = Query("KUF", "EVN", DEPART)
    original = Offer("tutu", 8000, airline="Аэрофлот", url="https://tutu.ru/offer", url_is_direct=True)
    cheaper = Offer("aviasales", 5000, airline="Победа")
    rows = compact_keyboard("result", has_more=False, offers=[original])
    original_button = rows[0][0][1]
    store.put(1, q, [SiteResult("tutu", True, [original])], "any", [cheaper, original],
              pool=[cheaper, original], result_id="result")
    reply = dialog.on_callback(1, original_button)[0]
    markup = to_reply_markup(reply.keyboard)

    assert reply.edit
    assert "Аэрофлот" in reply.text
    assert markup["inline_keyboard"][0] == [{"text": "К билету", "url": original.url}]


def test_legacy_database_and_budget_mode(tmp_path):
    path = tmp_path / "subscriptions.sqlite"
    with sqlite3.connect(path) as connection:
        legacy = SCHEMA.replace(",\n    notification_mode      TEXT NOT NULL DEFAULT 'all'", "")
        connection.executescript(legacy)
        connection.execute(
            "INSERT INTO subscriptions (chat_id, origin, destination, depart, adults, baggage_mode, "
            "criteria, created_at) VALUES (1, 'KUF', 'EVN', '2026-12-18', 1, 'any', '{}', 1)"
        )

    store = SubscriptionStore(path)
    sub = store.get(1)
    assert sub.notification_mode == "all"
    assert not store.set_notification_mode(sub.id, 1, "budget")
    assert store.set_threshold(sub.id, 1, 10500, mode="budget")
    sub = SubscriptionStore(path).get(1)
    assert evaluate(sub, 11500, "new", 1, [], reference_price=10000) == []
    assert evaluate(sub, 10500, "new", 1, [], reference_price=10000) == ["ниже вашего порога 10500 ₽"]

    assert store.set_notification_mode(sub.id, 1, "drop")
    sub = store.get(1)
    assert evaluate(sub, 11500, "new", 1, [], reference_price=10000) == []
    assert evaluate(sub, 9000, "new", 1, [], reference_price=10000) == ["упала на 1000 ₽ (10%)"]

    assert store.set_notification_mode(sub.id, 1, "changes")
    sub = store.get(1)
    assert evaluate(sub, 11500, "new", 1, [], reference_price=10000) == ["подорожала на 1500 ₽ (15%)"]
