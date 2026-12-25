"""Доступность фактических поисков для прогноза до и после очистки истории."""
import sqlite3
from datetime import date, datetime, timedelta

import pytest

from avia import forecast
from avia.history import PriceHistory
from avia.models import Leg, Offer, Query, SiteResult

DAY = date(2026, 11, 1)
NOW = datetime(2026, 11, 1, 10).timestamp()
AFTER_PRUNE = datetime(2026, 12, 20, 10).timestamp()
Q = Query("MOW", "AER", date(2027, 1, 10))


def test_search_snapshots_separate_currencies_fares_and_sites(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    history.annotate(Q, [
        SiteResult("z", True, [
            Offer("z", 5000, offer_id="1"),
            Offer("z", 9000, offer_id="2", baggage="с багажом"),
            Offer("z", 6100, offer_id="3", baggage="без багажа"),
            Offer("z", 50, currency="USD", offer_id="4"),
            Offer("z", 0, offer_id="invalid"),
        ]),
        SiteResult("a", True, [Offer("a", 4900, offer_id="5"), Offer("a", 9100, offer_id="6")]),
        SiteResult("cached", True, [Offer("cached", 500, offer_id="7")], cached=True),
        SiteResult("failed", False, [Offer("failed", 400, offer_id="8")]),
        SiteResult("aviasales_cache", True, [Offer("aviasales_cache", 200, offer_id="9")]),
    ], now=NOW, search_id="first")

    rows = history.get_forecast_searches()
    assert all(r["return_date"] == "" and r["day"] == DAY.isoformat() for r in rows)
    assert {(r["currency"], r["baggage"]): (r["sites"], r["price"], r["second_price"], r["offers"])
            for r in rows} == {
        ("RUB", ""): ("a,z", 4900, 5000, 3),
        ("RUB", "without"): ("z", 6100, None, 1),
        ("RUB", "with"): ("z", 9000, None, 1),
        ("USD", ""): ("z", 50, None, 1),
    }
    history.rebuild_all_route_daily()
    history.prune(keep_days=45, now=AFTER_PRUNE)
    assert rows == PriceHistory(history.path).get_forecast_searches()


def test_partial_ttl_does_not_inflate_min_price_on_rebuild(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    fixed = SiteResult("a", True, [Offer("a", 4500, offer_id="fixed")])
    for offset, price in [(0, 6100), (1, 5300), (2, 5300)]:
        other = SiteResult("b", True, [Offer("b", price, offer_id="other")])
        history.annotate(Q, [fixed, other], now=NOW + offset, search_id=f"s{offset}")

    with history._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 3
    rows = history.get_forecast_searches()
    assert [(r["search_id"], r["price"], r["second_price"], r["sites"]) for r in rows] == [
        ("s0", 4500, 6100, "a,b"), ("s1", 4500, 5300, "a,b")
    ]
    history.rebuild_route_daily(DAY)
    assert history.get_forecast_searches() == rows
    history.prune(keep_days=45, now=AFTER_PRUNE)
    assert history.get_forecast_searches() == rows


def test_forecast_backfill_uses_raw_searches_and_obeys_cutoff(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    with history._connect() as db:
        # Имитируем базу до миграции. Записи без search_id группируются по минуте.
        db.execute("DROP TABLE forecast_searches")
        db.executemany(
            """INSERT INTO price_history
               (origin, destination, depart, return_date, adults, offer_id, site, price, currency, observed_at, search_id)
               VALUES ('MOW','LED','2027-01-21','2027-01-30',2,'x','a',?,'RUB',?,?)""",
            [(4500, NOW, None), (4000, NOW + 1, None), (4800, NOW - 86400, "yesterday"), (5900, NOW + 60, "s2")],
        )
    history = PriceHistory(history.path)
    history.rebuild_all_route_daily()
    rows = history.get_forecast_searches()
    assert [r["price"] for r in rows] == [4800, 4000, 5900]
    assert rows[1]["second_price"] == 4500 and rows[1]["adults"] == 2
    assert rows[1]["return_date"] == "2027-01-30"
    assert history.get_forecast_searches(since=DAY, until=NOW) == []
    assert history.get_forecast_searches(since=DAY, until=NOW + 1) == rows[1:2]
    assert history.get_forecast_searches(since=DAY + timedelta(days=1)) == []

    # Пересчёт идентичных данных не переписывает сводки.
    with history._connect() as db:
        db.execute("CREATE TRIGGER no_updates BEFORE UPDATE ON forecast_searches "
                   "BEGIN SELECT RAISE(FAIL, 'unexpected update'); END")
    history.rebuild_all_route_daily()
    assert rows == history.get_forecast_searches()


def test_prune_does_not_delete_raw_searches_on_failed_rollup(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    history.annotate(Q, [SiteResult("a", True, [Offer("a", 5000, offer_id="o")])], now=NOW)
    with history._connect() as db:
        db.execute("DELETE FROM forecast_searches")
        db.execute("CREATE TRIGGER fail_write BEFORE INSERT ON forecast_searches "
                   "BEGIN SELECT RAISE(FAIL, 'rollup failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="rollup failed"):
        history.prune(keep_days=45, now=AFTER_PRUNE)
    with history._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 1
        db.execute("DROP TRIGGER fail_write")
    assert history.prune(keep_days=45, now=AFTER_PRUNE) == 1
    assert history.get_forecast_searches()[0]["price"] == 5000


def test_third_price_backfill_survives_prune_and_upgrade(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    history.annotate(Q, [SiteResult("a", True, [
        Offer("a", n, offer_id=str(n)) for n in (6200, 6700, 5000, 5700)
    ])], now=NOW, search_id="first")
    assert history.get_forecast_searches()[0]["third_price"] == 6200
    with history._connect() as db:
        db.execute("ALTER TABLE forecast_searches DROP COLUMN third_price")
    upgraded = PriceHistory(history.path)
    upgraded.prune(keep_days=45, now=AFTER_PRUNE)
    [row] = upgraded.get_forecast_searches()
    assert (row["price"], row["second_price"], row["third_price"]) == (5000, 5700, 6200)


def test_unconfirmed_return_leg_and_partial_results_stay_out_of_training(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    q = Query("MOW", "AER", date(2027, 1, 10), adults=2, return_date=date(2027, 1, 16))
    history.annotate(q, [
        SiteResult("a", True, [
            Offer("a", 22000, back=Leg(), offer_id="ok"),
            Offer("a", 12000, offer_id="only-outbound"),
            Offer("a", 13000, back=Leg(depart_at="2027-01-17T17:15"), offer_id="wrong-date"),
        ]),
        SiteResult("b", True, [Offer("b", 20000, back=Leg(), offer_id="partial")], partial=True),
    ], now=NOW)
    [row] = history.get_forecast_searches()
    assert row["price"] == 22000 and row["offers"] == 1 and row["sites"] == "a"
    with history._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM price_history").fetchone()[0] == 4
        db.execute("DELETE FROM forecast_searches")
    history.rebuild_all_route_daily()
    assert history.get_forecast_searches() == [row]


def test_cached_aviasales_aliases_never_count_as_live_fares(tmp_path):
    history = PriceHistory(tmp_path / "h.sqlite")
    history.annotate(Q, [
        SiteResult("aviasales_cache", True, [Offer("aviasales (кэш)", 3000, offer_id="cache")]),
        SiteResult("aviasales_cache", True, [Offer("alias", 3200, offer_id="alias")]),
        SiteResult("a", True, [Offer("a", 4800, offer_id="ok")]),
    ], now=NOW)
    history.rebuild_all_route_daily()
    [row] = forecast._searches(history, until=NOW)
    assert row.sites == "a" and row.min_price == 4800
    with history._connect() as db:
        db.execute("UPDATE forecast_searches SET sites='a,aviasales (кэш)'")
    assert not forecast._searches(history, until=NOW)
