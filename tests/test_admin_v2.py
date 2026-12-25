import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from avia.admin_service import AdminService, MAINTENANCE
from avia.billing import BillingStore, is_infinite_until
from avia.models import Offer, SiteResult
from test_admin_panel import make_bot

pytestmark = pytest.mark.asyncio


@pytest.fixture
def bot(tmp_path):
    b = make_bot(tmp_path, {1, 9})
    b.billing = BillingStore(b.users.path, settings=b.s)
    for i in [1, 2, 3, 4, 5]:
        b.users.register(i, f"user{i}", now=time.time() - (700000 if i == 4 else i))
    b.users.set_blocked(5, True)
    b.billing.grant_manual(1, 3, "plus", days=30)
    return b


def msg(uid=1, **kwargs):
    return {"chat": {"id": uid, "type": "private"}, "from": {"id": uid}, **kwargs}


async def click(bot, action, mid=101, uid=1):
    await bot.handle_callback(
        {
            "id": "cq",
            "from": {"id": uid},
            "message": msg(uid, message_id=mid),
            "data": "adm:" + action,
        }
    )


async def test_stores_and_counts(bot):
    u = bot.users
    assert u.find("@USER2") == u.find("2")
    assert u.find("") is None
    assert u.recent_page(1, 1) == ([u.get(2)], 5)
    assert u.try_use_search(2, 10)
    assert u.get(2).searches_today() == 1
    assert u.get(2).searches_today(time.time() + 90000) == 0
    assert bot.admin_service.audiences() == dict(
        all={1, 2, 3, 4}, free={2, 4}, plus={3}, act7={1, 2, 3}, sleep7={4}
    )
    assert bot.billing.list_active_plus()[0][0].scope_id == 3
    assert bot.billing.list_active_plus(offset=1) == ([], 1)


async def test_broadcast(bot, monkeypatch):
    original = bot.call

    async def call(method, **kw):
        if method == "sendMessage" and kw["chat_id"] == 4:
            raise RuntimeError("403 Forbidden: bot was blocked by the user")
        return await original(method, **kw)

    monkeypatch.setattr(bot, "call", call)
    svc = bot.admin_service
    await click(bot, "bc")
    await click(bot, "bc:aud:free")
    entities = [dict(type="bold", offset=0, length=2)]
    await bot.handle(msg(text="Hi", entities=entities))
    await click(bot, "bc:btn:search")
    await click(bot, "bc:bonus:7")
    await click(bot, "bc:preview")
    mid = bot.next_msg_id
    await click(bot, "bc:send", mid)
    await svc.job
    await click(bot, "bc:send", mid)
    sent = [p for m, p in bot.calls if m == "sendMessage" and p["chat_id"] == 2]
    assert len(sent) == 1 and sent[0]["entities"] == entities
    assert (
        sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "menu:go"
    )
    assert bot.users.get(4).blocked
    assert bot.billing.active_plus_user_ids() == {2, 3}
    last = bot.users.last_revocable_broadcast()
    assert last["delivered"] == last["message_count"] == 1
    [(target, message_id)] = bot.users.broadcast_messages(last["id"])
    assert target == 2
    await click(bot, "bc:revoke")
    await click(bot, "bc:revoke_ok", bot.next_msg_id)
    await svc.job
    assert ("deleteMessage", dict(chat_id=2, message_id=message_id)) in bot.calls
    assert not bot.users.last_revocable_broadcast()


async def test_photo_url_and_cancel(bot):
    await click(bot, "bc:aud:all")
    await bot.handle(
        msg(photo=[{"file_id": "small"}, {"file_id": "big"}], caption="Hello")
    )
    await click(bot, "bc:btn:plus")
    draft = bot.admin_service.drafts[1]
    assert draft["button"]["callback_data"] == "pay:menu"
    await click(bot, "bc:btn:none")
    assert not draft["button"]
    await click(bot, "bc:btn:url")
    await bot.handle(msg(text="x | javascript:bad"))
    assert 1 in bot.admin_service.pending
    await bot.handle(msg(text="Go | https://example.com"))
    await click(bot, "bc:preview")
    photo = bot.calls[-2][1]
    assert photo["photo"] == "big" and photo["caption"] == "Hello"
    assert photo["reply_markup"]["inline_keyboard"] == [
        [dict(text="Go", url="https://example.com")]
    ]
    await click(bot, "bc:cancel")
    assert not bot.admin_service.drafts
    await click(bot, "bc:send")
    assert bot.admin_service.job is None


async def test_crm(bot):
    await click(bot, "crm:search")
    await click(bot, "bc:aud:all", uid=9)
    await bot.handle(msg(text="@User2"))
    assert "Карточка" in bot.calls[-1][1]["text"]
    assert 9 in bot.admin_service.pending
    for action in ("block", "unblock"):
        await click(bot, "u:2:" + action)
        assert bot.users.get(2).blocked == (action == "block")
    await click(bot, "u:1:block")
    assert not bot.users.get(1).blocked
    await click(bot, "u:2:dm")
    await bot.handle(msg(photo=[{"file_id": "img"}], caption="OK"))
    assert any(
        m == "sendPhoto" and p["chat_id"] == 2 and p["caption"] == "OK"
        for m, p in bot.calls
    )
    await click(bot, "u:2:dm")
    await bot.handle(msg(text="Hello"))
    assert any(p.get("chat_id") == 2 and p.get("text") == "Hello" for _, p in bot.calls)


async def test_plus(bot):
    until = bot.billing.active_plus_for_user(3).valid_until
    for days in (7, 30, 90):
        await click(bot, f"u:3:plus:{days}")
        until += days * 86400
        assert bot.billing.active_plus_for_user(3).valid_until == until
    await click(bot, "u:3:plus:inf")
    assert is_infinite_until(bot.billing.active_plus_for_user(3).valid_until)
    await click(bot, "u:3:plus:off")
    assert not bot.billing.active_plus_user_ids()
    bot.billing.grant_manual(1, 2, "b2b_start")
    await click(bot, "u:2:plus:7")
    assert bot.billing.active_b2b_for_user(2)


@pytest.mark.parametrize(
    "section",
    [
        "crm",
        "crm:recent:0",
        "crm:top",
        "crm:plus:0",
        "fleet",
        "analytics",
        "sys",
        "sys:errors",
    ],
)
async def test_hubs(bot, section):
    await click(bot, section)
    assert bot.calls[-1][0] == "editMessageText"
    assert bot.calls[-1][1]["reply_markup"]["inline_keyboard"]


async def test_gate(bot):
    await click(bot, "sys:maint", uid=2)
    assert not bot.admin_service.is_maintenance
    await click(bot, "sys:maint")
    assert AdminService(bot).is_maintenance
    await bot.handle(msg(2, text="/start"))
    assert bot.calls[-1][1]["text"] == MAINTENANCE
    await click(bot, "crm", uid=2)
    assert bot.calls[-1] == (
        "answerCallbackQuery",
        dict(callback_query_id="cq", text=MAINTENANCE),
    )
    await bot.handle(msg(text="/admin"))
    assert "ТЕХРАБОТ" in bot.calls[-1][1]["text"]
    await click(bot, "sys:maint")
    assert not AdminService(bot).is_maintenance


async def test_cache_and_errors(bot):
    bot.fresh_cache = MagicMock()
    bot.deep_cache = MagicMock()
    await click(bot, "sys:cache_clear")
    bot.deep_cache.clear.assert_called_once()
    bot.fresh_cache.clear.assert_called_once()
    bot.metrics = MagicMock()
    bot.metrics.recent_errors.return_value = [
        dict(site="test", ts=time.time(), error="<err>")
    ]
    await click(bot, "sys:errors")
    args = bot.metrics.recent_errors.call_args.kwargs
    assert args["limit"] == 20 and abs(time.time() - args["since_ts"] - 86400) < 2
    assert "&lt;err&gt;" in bot.calls[-1][1]["text"]


async def test_pipeline(bot, monkeypatch):
    search = AsyncMock(return_value=[SiteResult("test", True, [Offer("test", 999)])])
    monkeypatch.setattr("avia.pipeline.search", search)
    await click(bot, "test:MOW:LED")
    assert search.await_args.kwargs["priority"] == 0
    assert search.await_args.args[0].destination == "LED"
    assert "999" in bot.calls[-1][1]["text"]


async def test_commands(bot, caplog):
    bot.call = AsyncMock(side_effect=[True, RuntimeError("chat missing"), True])
    await bot.admin_service.set_commands()
    calls = [c.kwargs for c in bot.call.await_args_list]
    assert calls[0]["scope"] == {"type": "default"}
    assert all(c["command"] != "admin" for c in calls[0]["commands"])
    assert {c["scope"]["chat_id"] for c in calls[1:]} == {1, 9}
    for c in calls[1:]:
        assert c["scope"]["type"] == "chat"
        assert c["commands"] == calls[0]["commands"] + [
            dict(command="admin", description="Панель администратора")
        ]
    assert "setMyCommands" in caplog.text


async def test_stale_preview_and_changed_audience(bot):
    assert bot.users.searches_today(2) == bot.users.searches_today(22) == 0
    await click(bot, "bc:aud:free")
    await bot.handle(msg(text="Hi"))
    await click(bot, "bc:preview")
    await click(bot, "bc:send", bot.next_msg_id - 1)
    assert not bot.admin_service.job
    await click(bot, "bc:preview")
    bot.users.register(11)
    await click(bot, "bc:send", bot.next_msg_id)
    assert not bot.admin_service.job
    assert bot.admin_service.drafts[1]["recipient_count"] == 3


async def test_old_b2b_invoice_and_buttons(bot):
    from avia.billing import BillingService

    bot.billing_service = BillingService(bot, bot.billing)
    for data in ("pay:buy:b2b_start", "b2b:waitlist:b2b_pro"):
        await bot.handle_callback(
            {
                "id": "cq",
                "from": {"id": 2},
                "message": msg(2, message_id=1),
                "data": data,
            }
        )
        assert "недоступен" in bot.calls[-1][1]["text"]
    old = bot.billing.create_order(2, "b2b_start")
    ok, error = bot.billing.validate_pre_checkout(
        f"ord:{old.id}", 2, "XTR", old.stars_amount
    )
    assert not ok and "недоступен" in error
    await click(bot, "stars")
    assert "B2B" not in str(bot.calls[-1])
