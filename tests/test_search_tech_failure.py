"""Тесты обработки полного технического отказа пользовательского поиска.

Проверяет:
1. Дружелюбное сообщение «К сожалению, поиск сейчас недоступен по техническим причинам. Приносим извинения за неудобства. Попробуйте позже.»
2. Возврат попытки поиска для live и deep поисков.
3. Внутренний структурированный лог: search_id, маршрут, дата, источник, типы ошибок каждого сайта.
4. Отсутствие утечки токенов, секретных URL и персональных данных в логе.
5. Несмешивание с успешным поиском без билетов, фильтрами и неподдерживаемыми аэропортами.
6. Сохранение частичных успехов (хоть один сайт ответил — показ билетов, попытка не возвращается).
7. Ограниченный повтор доказуемо временных ошибок (HTTP 502/503/504, таймаут, разрыв связи) в SearchGuard и droidhub.
"""
from __future__ import annotations

import asyncio
from datetime import date
import json
import logging
from unittest.mock import MagicMock

import httpx
import pytest

from avia.bot import (
    TECH_FAILURE_USER_MESSAGE,
    classify_site_error_type,
    is_total_technical_failure,
    is_unsupported_error,
    log_total_technical_failure,
)
from avia.config import Settings, SiteConfig
from avia.criteria import SearchCriteria
from avia.dialog import DeepSearchRequest, SearchRequest, Session, Step
from avia.droidhub import DroidhubError, _is_retryable_error
from avia.guard import SearchGuard, is_transient_error
from avia.models import Offer, Query, SiteResult
from tests.test_search_refund import (
    ADMIN_ID,
    PERSON_ID,
    SPENT_BEFORE,
    FakeSearch,
    all_down,
    clock,  # noqa: F401
    counters,
    deep,
    live,
    make_bot,
    sent_texts,
    today_count,
)

QUERY = Query(origin="MOW", destination="ALA", depart=date(2026, 12, 10))


# --- Проверка логики классификации полного отказа ---


def test_is_total_technical_failure_classification():
    # Пустой список результатов — полный отказ
    assert is_total_technical_failure([]) is True

    # Все сайты упали с техническими ошибками — полный отказ
    down_results = [
        SiteResult("site1", False, [], error="сайт временно недоступен"),
        SiteResult("site2", False, [], error="таймаут"),
    ]
    assert is_total_technical_failure(down_results) is True

    # Успешный поиск без билетов (any ok == True) — НЕ технический отказ
    empty_ok_results = [
        SiteResult("site1", True, []),
        SiteResult("site2", False, [], error="таймаут"),
    ]
    assert is_total_technical_failure(empty_ok_results) is False

    # Поиск с билетами — НЕ технический отказ
    with_offers = [
        SiteResult("site1", True, [Offer("site1", 5000)]),
    ]
    assert is_total_technical_failure(with_offers) is False

    # Все сайты отклонили из-за неподдерживаемого аэропорта — НЕ технический отказ
    unsupported_airports = [
        SiteResult("site1", False, [], error="сайт не ищет по отдельному аэропорту"),
        SiteResult("site2", False, [], error="сайт не ищет по отдельному аэропорту"),
    ]
    assert is_total_technical_failure(unsupported_airports) is False

    # Все сайты отклонили из-за неподдерживаемого направления/типа
    unsupported_rt = [
        SiteResult("site1", False, [], error="для этого сайта обратные билеты пока не поддерживаются"),
    ]
    assert is_total_technical_failure(unsupported_rt) is False

    # Один сайт не поддерживает аэропорт, а второй (поддерживаемый) упал с техошибкой — полный отказ!
    mixed_unsupported_and_tech_fail = [
        SiteResult("site1", False, [], error="сайт не ищет по отдельному аэропорту"),
        SiteResult("site2", False, [], error="таймаут"),
    ]
    assert is_total_technical_failure(mixed_unsupported_and_tech_fail) is True


def test_classify_site_error_type():
    assert classify_site_error_type(SiteResult("s", False, [], error="502 Bad Gateway")) == "http_502"
    assert classify_site_error_type(SiteResult("s", False, [], error="503 Service Unavailable")) == "http_503"
    assert classify_site_error_type(SiteResult("s", False, [], error="504 Gateway Timeout")) == "http_504"
    assert classify_site_error_type(SiteResult("s", False, [], error="таймаут ожидания")) == "timeout"
    assert classify_site_error_type(SiteResult("s", False, [], error="нет сети")) == "network_error"
    assert classify_site_error_type(SiteResult("s", False, [], error="сайт показал капчу", captcha=True)) == "captcha"
    assert classify_site_error_type(SiteResult("s", False, [], error="сайт временно недоступен")) == "unavailable"
    assert classify_site_error_type(SiteResult("s", False, [], error="парсер вернул 0 вариантов")) == "empty_result"
    assert classify_site_error_type(SiteResult("s", False, [], error="сайт не ищет по отдельному аэропорту")) == "unsupported_airport"
    assert classify_site_error_type(SiteResult("s", False, [], error="для этого сайта обратные билеты пока не поддерживаются")) == "unsupported_roundtrip"


def test_structured_log_content_and_safety(caplog):
    caplog.set_level(logging.WARNING, logger="avia.bot")
    q = Query(origin="MOW", destination="LED", depart=date(2026, 12, 10))
    secret_token = "SECRET_TOKEN_XYZ123"
    results = [
        SiteResult("aviasales", False, [], error=f"таймаут при запросе {secret_token}"),
        SiteResult("yandex", False, [], error="502 Bad Gateway"),
    ]
    settings = Settings(
        sites=[
            SiteConfig(name="aviasales", url_template="http://aviasales", source="browser"),
            SiteConfig(name="yandex", url_template="http://yandex", source="browser"),
        ],
        tg_token="bot_token",
        tg_allowed_ids={123},
    )

    log_data = log_total_technical_failure("test_search_id_123", q, results, source="live", settings=settings)

    assert log_data["event"] == "total_search_technical_failure"
    assert log_data["search_id"] == "test_search_id_123"
    assert log_data["route"] == "MOW-LED"
    assert log_data["origin"] == "MOW"
    assert log_data["destination"] == "LED"
    assert log_data["depart"] == "2026-12-10"
    assert log_data["source"] == "live"
    assert log_data["site_errors"]["aviasales"]["error_type"] == "timeout"
    assert log_data["site_errors"]["aviasales"]["source"] == "browser"
    assert log_data["site_errors"]["yandex"]["error_type"] == "http_502"

    log_str = json.dumps(log_data)
    assert secret_token not in log_str
    assert "SECRET" not in log_str
    assert "bot_token" not in log_str


# --- Интеграционные тесты живого и глубокого поиска ---


@pytest.mark.asyncio
async def test_live_search_total_technical_failure_message_and_refund(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="avia.bot")
    bot = make_bot(tmp_path)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id="d1")

    # Имитируем полный отказ всех сайтов
    results = [
        SiteResult("site1", False, [], error="502 Bad Gateway"),
        SiteResult("site2", False, [], error="таймаут"),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))

    texts = sent_texts(bot)
    assert len(texts) == 2  # сообщение ожидания и дружелюбное сообщение
    assert TECH_FAILURE_USER_MESSAGE in texts[-1]
    assert "К сожалению, поиск сейчас недоступен по техническим причинам." in texts[-1]

    # Проверяем возврат попытки
    assert today_count(bot) == SPENT_BEFORE

    # Сессия переведена в DONE и есть кнопка нового поиска
    session = bot.dialog.sessions[PERSON_ID]
    assert session.step == Step.DONE
    assert PERSON_ID not in bot.busy

    # Проверяем структурированный лог
    records = [r for r in caplog.records if "Полный технический отказ пользовательского поиска" in r.getMessage()]
    assert len(records) == 1
    log_text = records[0].getMessage()
    assert "total_search_technical_failure" in log_text
    assert "MOW-ALA" in log_text
    assert "site1" in log_text and "http_502" in log_text
    assert "site2" in log_text and "timeout" in log_text
    # Нет chat_id (персональных данных) в структурированном JSON лога
    assert f'"chat_id": {PERSON_ID}' not in log_text


@pytest.mark.asyncio
async def test_deep_search_total_technical_failure_message_and_refund(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="avia.bot")
    bot = make_bot(tmp_path)
    # Помещаем снимок в store, чтобы глубокий поиск запустился
    bot.store.put(PERSON_ID, QUERY, [], "any", [])
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.DONE, dialog_id="d1")

    results = [
        SiteResult("site1", False, [], error="сайт временно недоступен"),
        SiteResult("site2", False, [], error="нет сети"),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    await bot._run_deep_search(PERSON_ID, DeepSearchRequest(query=QUERY))

    texts = sent_texts(bot)
    assert TECH_FAILURE_USER_MESSAGE in texts[-1]
    assert today_count(bot) == SPENT_BEFORE
    assert PERSON_ID not in bot.busy

    records = [r for r in caplog.records if "Полный технический отказ пользовательского поиска" in r.getMessage()]
    assert len(records) == 1
    assert '"source": "deep"' in records[0].getMessage()


@pytest.mark.asyncio
async def test_live_search_success_without_tickets_keeps_attempt_and_normal_message(tmp_path):
    bot = make_bot(tmp_path)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id="d1")

    # Успешный опрос без найденных билетов
    results = [
        SiteResult("site1", True, []),
        SiteResult("site2", True, []),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))

    texts = sent_texts(bot)
    # Дружелюбное сообщение о техошибке НЕ показывается
    assert TECH_FAILURE_USER_MESSAGE not in texts[-1]
    assert "Билетов не нашлось" in texts[-1]

    # Попытка остаётся списанной (успешный замер)
    assert today_count(bot) == SPENT_BEFORE + 1


@pytest.mark.asyncio
async def test_live_search_with_criteria_filtering_keeps_attempt_and_normal_message(tmp_path):
    bot = make_bot(tmp_path)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id="d1")

    # Билет есть, но он не подходит по фильтрам (например, фильтр только прямые)
    results = [
        SiteResult("site1", True, [Offer("site1", 5000, transfers=2)]),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    req = SearchRequest(query=QUERY, criteria=SearchCriteria(max_transfers=0))
    await bot._run_search(PERSON_ID, req)

    texts = sent_texts(bot)
    assert TECH_FAILURE_USER_MESSAGE not in texts[-1]
    assert "Билетов не нашлось" in texts[-1]
    assert today_count(bot) == SPENT_BEFORE + 1


@pytest.mark.asyncio
async def test_live_search_unsupported_airports_keeps_normal_reply(tmp_path):
    bot = make_bot(tmp_path)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id="d1")

    # Оба сайта отклонили из-за отдельного аэропорта
    results = [
        SiteResult("site1", False, [], error="сайт не ищет по отдельному аэропорту"),
        SiteResult("site2", False, [], error="сайт не ищет по отдельному аэропорту"),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))

    texts = sent_texts(bot)
    # Это не технический сбой, а неподдерживаемый аэропорт
    assert TECH_FAILURE_USER_MESSAGE not in texts[-1]
    assert "сайт не ищет по отдельному аэропорту" in texts[-1]


@pytest.mark.asyncio
async def test_partial_success_shows_offers_and_keeps_attempt(tmp_path):
    bot = make_bot(tmp_path)
    bot.dialog.sessions[PERSON_ID] = Session(step=Step.SEARCHING, dialog_id="d1")

    # site1 успешно вернул билет, site2 упал с ошибкой 502
    results = [
        SiteResult("site1", True, [Offer("site1", 7500, airline="AirTest")]),
        SiteResult("site2", False, [], error="502 Bad Gateway"),
    ]
    bot_search = FakeSearch(lambda: results)
    import avia.bot
    avia.bot.search = bot_search

    await bot._run_search(PERSON_ID, SearchRequest(query=QUERY))

    texts = sent_texts(bot)
    assert TECH_FAILURE_USER_MESSAGE not in texts[-1]
    assert "7 500" in texts[-1] or "7\xa0500" in texts[-1]
    # Попытка списана, так как человек получил билеты
    assert today_count(bot) == SPENT_BEFORE + 1


# --- Тесты повтора доказуемо временных ошибок ---


@pytest.mark.asyncio
async def test_search_guard_retries_transient_http_502_503_504():
    guard = SearchGuard(min_interval=0.01, retry_delay=0.01)

    for status_code in (502, 503, 504):
        call_count = 0

        async def flaky_factory():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                req = httpx.Request("GET", "http://test")
                resp = httpx.Response(status_code, request=req)
                raise httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)
            return "ok"

        res, cached = await guard.run(f"site_{status_code}", "query", flaky_factory, live=True)
        assert res == "ok"
        assert call_count == 2, f"Должен быть ровно один повтор для {status_code}"


@pytest.mark.asyncio
async def test_search_guard_does_not_retry_non_transient_http_errors():
    guard = SearchGuard(min_interval=0.01, retry_delay=0.01)

    for status_code in (400, 401, 403, 404, 500):
        call_count = 0

        async def non_transient_factory():
            nonlocal call_count
            call_count += 1
            req = httpx.Request("GET", "http://test")
            resp = httpx.Response(status_code, request=req)
            raise httpx.HTTPStatusError(f"HTTP {status_code}", request=req, response=resp)

        with pytest.raises(httpx.HTTPStatusError):
            await guard.run(f"site_perm_{status_code}", "query", non_transient_factory, live=True)
        assert call_count == 1, f"Не должно быть повтора для HTTP {status_code}"


def test_droidhub_retryable_error_transient_codes():
    # 502, 503, 504, 429 — временные ошибки, разрешающие повтор на другом телефоне
    err502 = DroidhubError("телефон недоступен", status_code=502)
    err503 = DroidhubError("сервис временно недоступен", status_code=503)
    err504 = DroidhubError("шлюз не ответил", status_code=504)
    err429 = DroidhubError("очередь занята", status_code=429)

    assert _is_retryable_error(err502) is True
    assert _is_retryable_error(err503) is True
    assert _is_retryable_error(err504) is True
    assert _is_retryable_error(err429) is True

    # 401/403 — перманентные ошибки авторизации, повтор запрещён
    err401 = DroidhubError("не авторизован", status_code=401)
    err403 = DroidhubError("доступ запрещён", status_code=403)
    assert _is_retryable_error(err401) is False
    assert _is_retryable_error(err403) is False

    # Капча — не подлежит слепому повтору как временная сетевая ошибка
    err_captcha = DroidhubError("сайт показал капчу")
    assert _is_retryable_error(err_captcha) is False
