"""Тесты backup_all (включая forecast_observations) и отправки бэкапов в Telegram."""
from __future__ import annotations

import gzip
import sqlite3
from pathlib import Path

import pytest

from avia import backup_crypto
from avia.backup import backup_all
from avia.backup_send import BackupSender


def _make_db(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, val TEXT)")
    conn.execute("INSERT INTO t (val) VALUES ('ok')")
    conn.commit()
    conn.close()


def test_backup_all_includes_forecast_observations(tmp_path: Path):
    state_dir = tmp_path / "state"
    dest_dir = state_dir / "backups"
    _make_db(state_dir / "users.sqlite")
    _make_db(state_dir / "forecast" / "aviasales_observations.sqlite")

    created = backup_all(state_dir, dest_dir, keep=5)
    names = {p.name for p in created}
    assert any(n.startswith("users-") and n.endswith(".sqlite.gz") for n in names)
    assert any(n.startswith("forecast_observations-") and n.endswith(".sqlite.gz") for n in names)


@pytest.mark.asyncio
async def test_backup_sender_disabled_without_key_or_allow_plain(tmp_path: Path):
    calls: list[tuple[str, dict]] = []

    async def fake_call(method: str, **kwargs):
        calls.append((method, kwargs))
        return {"ok": True}

    sender = BackupSender(
        storage_dir=tmp_path / "state",
        backup_dir=tmp_path / "state" / "backups",
        chat_id=123,
        call_api=fake_call,
    )
    assert not sender.enabled
    assert "BACKUP_PUBLIC_KEY" in (sender.disable_reason or "")
    res = await sender.deliver(now=1_000_000.0)
    assert res["status"] == "disabled"
    assert calls == []


@pytest.mark.asyncio
async def test_backup_sender_plain_mode_skips_oversized_and_persists_schedule(tmp_path: Path):
    state_dir = tmp_path / "state"
    backup_dir = state_dir / "backups"
    backup_dir.mkdir(parents=True)
    _make_db(state_dir / "users.sqlite")
    _make_db(state_dir / "subscriptions.sqlite")
    backup_all(state_dir, backup_dir, keep=5, now=1_000_000.0)

    # Имитируем тяжёлый history.sqlite.gz (> 1 МБ) при лимите max_mb=1
    big_file = backup_dir / "history-20261225-0400.sqlite.gz"
    big_file.write_bytes(gzip.compress(b"x" * 100) + b"0" * (2 * 1024 * 1024))

    calls: list[tuple[str, dict]] = []

    async def fake_call(method: str, **kwargs):
        calls.append((method, kwargs))
        return {"ok": True}

    sender = BackupSender(
        storage_dir=state_dir,
        backup_dir=backup_dir,
        chat_id=42,
        call_api=fake_call,
        allow_plain=True,
        interval_days=3.5,
        max_mb=1,
    )
    assert sender.enabled
    assert sender.mode == "plain"
    assert sender.is_due(now=1_000_100.0)

    res = await sender.run_if_due(now=1_000_100.0)
    assert res is not None and res["status"] == "ok"
    assert len(calls) == 2
    assert all(m == "sendDocument" for m, _ in calls)
    assert any("history-20261225-0400.sqlite.gz" in (kw.get("caption") or "") for _, kw in calls)

    # Через 1 день ещё рано (интервал 3.5 дня)
    assert not sender.is_due(now=1_000_100.0 + 86400)
    # Через 3.6 дня снова пора (2 раза в неделю)
    assert sender.is_due(now=1_000_100.0 + 3.6 * 86400)


@pytest.mark.asyncio
async def test_backup_sender_failure_sets_retry_cooldown(tmp_path: Path):
    state_dir = tmp_path / "state"
    backup_dir = state_dir / "backups"
    backup_dir.mkdir(parents=True)
    _make_db(state_dir / "users.sqlite")
    backup_all(state_dir, backup_dir, keep=5, now=1_000_000.0)

    notified: list[str] = []

    async def failing_call(method: str, **kwargs):
        raise RuntimeError("network down")

    async def fake_notify(text: str):
        notified.append(text)

    sender = BackupSender(
        storage_dir=state_dir,
        backup_dir=backup_dir,
        chat_id=42,
        call_api=failing_call,
        allow_plain=True,
        notify_admins=fake_notify,
    )
    res = await sender.deliver(now=1_000_100.0)
    assert res["status"] == "failed"
    assert len(notified) == 1
    assert not sender.is_due(now=1_000_100.0 + 3600)
    assert sender.is_due(now=1_000_100.0 + 7 * 3600)


def test_backup_crypto_roundtrip_if_nacl_installed():
    pytest.importorskip("nacl")
    pub, priv = backup_crypto.generate_keypair()
    secret = b"sqlite-secret-payload"
    enc = backup_crypto.encrypt_bytes(secret, pub)
    assert enc.startswith(backup_crypto.MAGIC)
    assert secret not in enc
    assert backup_crypto.decrypt_bytes(enc, priv) == secret
