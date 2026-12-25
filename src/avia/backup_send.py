"""Отправка резервных копий баз SQLite владельцу в Telegram (по умолчанию 2 раза в неделю).

Как в проекте roulette:
- если задан `BACKUP_PUBLIC_KEY` и установлена библиотека `PyNaCl` — отправляет только
  зашифрованный файл `.sqlite.gz.enc` (приватного ключа на сервере нет);
- если ключа нет, открытый `.sqlite.gz` уходит ТОЛЬКО при явном `BACKUP_SEND_ALLOW_PLAIN=1`;
- файлы больше `BACKUP_SEND_MAX_MB` (по умолчанию 45 МБ, лимит Bot API — 50 МБ) не
  отправляются, а перечисляются в подписи, чтобы владелец видел, что они ждут выгрузки
  на второй сервер (`scripts/sync_backups_remote.sh`).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Any, Awaitable, Callable

from . import backup_crypto
from .backup import list_backups

log = logging.getLogger("avia.backup.send")

DAY = 86400.0
RETRY_AFTER_FAILURE_SECONDS = 6 * 3600.0
DEFAULT_INTERVAL_DAYS = 3.5  # 2 раза в неделю
DEFAULT_MAX_MB = 45
PLAIN_GZIP_MAGIC = b"\x1f\x8b"
STATE_FILENAME = "backup_send_state.json"
DEFAULT_DBS = ("users", "subscriptions", "metrics", "avia", "forecast_observations")


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _parse_dbs(raw: str | tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_DBS
    if isinstance(raw, (tuple, list)):
        items = [str(x).strip() for x in raw if str(x).strip()]
        return tuple(items) if items else DEFAULT_DBS
    items = [x.strip() for x in str(raw).split(",") if x.strip()]
    return tuple(items) if items else DEFAULT_DBS


class BackupSender:
    def __init__(
        self,
        *,
        storage_dir: Path | str,
        backup_dir: Path | str,
        chat_id: int | None,
        call_api: Callable[..., Awaitable[Any]],
        create_backup: Callable[[], list[Path]] | None = None,
        public_key: str = "",
        allow_plain: bool = False,
        interval_days: float = DEFAULT_INTERVAL_DAYS,
        max_mb: int = DEFAULT_MAX_MB,
        dbs: str | tuple[str, ...] | list[str] | None = None,
        enabled: bool = True,
        notify_admins: Callable[[str], Awaitable[Any]] | None = None,
    ) -> None:
        self.storage_dir = Path(storage_dir)
        self.backup_dir = Path(backup_dir)
        self.chat_id = chat_id
        self.call_api = call_api
        self.create_backup = create_backup
        self.public_key = (public_key or "").strip()
        self.allow_plain = bool(allow_plain)
        self.interval_days = max(0.5, float(interval_days))
        self.max_mb = max(1, min(49, int(max_mb)))
        self.dbs = _parse_dbs(dbs)
        self.requested_enabled = bool(enabled)
        self.notify_admins = notify_admins
        self._busy = False
        self.mode, self.disable_reason = self._resolve_mode()

    def _resolve_mode(self) -> tuple[str | None, str | None]:
        if not self.requested_enabled:
            return None, "отключена (BACKUP_SEND_ENABLED=0)"
        if self.chat_id is None:
            return None, "не задан получатель (BACKUP_SEND_CHAT_ID или TG_ALLOWED_IDS)"
        if self.public_key:
            try:
                backup_crypto.parse_public_key(self.public_key)
            except ValueError as exc:
                return None, f"неверный BACKUP_PUBLIC_KEY ({exc})"
            try:
                import nacl.public  # noqa: F401
            except ImportError:
                return None, "для шифрования не установлена библиотека PyNaCl"
            return "encrypted", None
        if self.allow_plain:
            return "plain", None
        return None, "не задан BACKUP_PUBLIC_KEY (для отправки без шифрования укажите BACKUP_SEND_ALLOW_PLAIN=1)"

    @property
    def enabled(self) -> bool:
        return self.mode is not None

    @property
    def state_path(self) -> Path:
        return self.storage_dir / STATE_FILENAME

    def _load_state(self) -> dict[str, float]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {k: float(v) for k, v in data.items() if isinstance(v, (int, float))}
        except FileNotFoundError:
            pass
        except Exception:
            log.warning("Не удалось прочитать %s", self.state_path.name)
        return {}

    def _save_state(self, state: dict[str, float]) -> None:
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        tmp.replace(self.state_path)

    def is_due(self, now: float | None = None) -> bool:
        if not self.enabled:
            return False
        ts = time.time() if now is None else float(now)
        state = self._load_state()
        failed_at = state.get("failed_at")
        if failed_at is not None and failed_at <= ts and (ts - failed_at) < RETRY_AFTER_FAILURE_SECONDS:
            return False
        sent_at = state.get("sent_at")
        if sent_at is None or sent_at > ts:
            return True
        return (ts - sent_at) >= self.interval_days * DAY

    def _latest_by_db(self) -> dict[str, dict[str, Any]]:
        latest: dict[str, dict[str, Any]] = {}
        for item in list_backups(self.backup_dir):
            db_name = str(item["db"])
            if db_name not in latest:
                latest[db_name] = item
        return latest

    def _select_files(self, now: float) -> tuple[list[Path], list[tuple[str, int]]]:
        """Возвращает (готовые к отправке файлы, пропущенные из-за размера [(имя, байты)])."""
        latest = self._latest_by_db()
        if not latest and self.create_backup is not None:
            self.create_backup()
            latest = self._latest_by_db()
        elif self.create_backup is not None:
            newest_ts = max((float(x["created_at"]) for x in latest.values()), default=0.0)
            if (now - newest_ts) > 24 * 3600:
                self.create_backup()
                latest = self._latest_by_db()

        max_bytes = self.max_mb * 1024 * 1024
        to_send: list[Path] = []
        skipped_large: list[tuple[str, int]] = []
        for db_name, item in sorted(latest.items()):
            path = self.backup_dir / str(item["name"])
            if not path.is_file():
                continue
            size = int(item["size"])
            if db_name in self.dbs:
                if size > max_bytes:
                    skipped_large.append((path.name, size))
                else:
                    to_send.append(path)
            elif size > max_bytes:
                skipped_large.append((path.name, size))
        return to_send, skipped_large

    def _prepare_payload(self, path: Path) -> tuple[str, bytes]:
        raw = path.read_bytes()
        if self.mode == "encrypted":
            payload = backup_crypto.encrypt_bytes(raw, self.public_key)
            if not payload.startswith(backup_crypto.MAGIC) or payload[len(backup_crypto.MAGIC):len(backup_crypto.MAGIC) + 2] == PLAIN_GZIP_MAGIC:
                raise RuntimeError("encryption verification failed")
            return f"{path.name}.enc", payload
        return path.name, raw

    def _caption(self, sent_names: list[str], skipped: list[tuple[str, int]], made_ts: float) -> str:
        mode_note = (
            "зашифровано (AVBK1)"
            if self.mode == "encrypted"
            else "БЕЗ шифрования (BACKUP_SEND_ALLOW_PLAIN=1)"
        )
        lines = [
            f"Резервная копия Aviaticket · {_stamp(made_ts)}",
            f"Режим: {mode_note}",
            f"Файлов отправлено: {len(sent_names)}",
        ]
        if skipped:
            details = ", ".join(f"{name} ({size / (1024 * 1024):.1f} МБ)" for name, size in skipped)
            lines.append(f"Не поместились в Telegram (>{self.max_mb} МБ): {details}")
            lines.append("Полный архив синхронизируется скриптом scripts/sync_backups_remote.sh.")
        if self.mode == "encrypted":
            lines.append("Расшифровка: python3 scripts/decrypt_backup.py ФАЙЛ.enc КЛЮЧ.priv ВЫХОД.sqlite.gz")
        return "\n".join(lines)

    async def deliver(self, now: float | None = None, *, record_state: bool = True) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "disabled", "reason": self.disable_reason, "sent": [], "skipped": []}
        if self._busy:
            return {"status": "busy", "sent": [], "skipped": []}
        ts = time.time() if now is None else float(now)
        self._busy = True
        try:
            to_send, skipped = await asyncio.to_thread(self._select_files, ts)
            if not to_send:
                if record_state:
                    state = self._load_state()
                    state["failed_at"] = ts
                    self._save_state(state)
                return {"status": "empty", "sent": [], "skipped": [n for n, _ in skipped]}

            sent_names: list[str] = []
            for idx, path in enumerate(to_send):
                filename, payload = await asyncio.to_thread(self._prepare_payload, path)
                caption = self._caption([p.name for p in to_send], skipped, ts) if idx == len(to_send) - 1 else None
                params: dict[str, Any] = {
                    "chat_id": self.chat_id,
                    "files": {"document": (filename, payload)},
                    "retries": 1,
                }
                if caption:
                    params["caption"] = caption
                await asyncio.wait_for(self.call_api("sendDocument", **params), timeout=120.0)
                sent_names.append(filename)

            if record_state:
                state = self._load_state()
                state["sent_at"] = ts
                state.pop("failed_at", None)
                self._save_state(state)
            log.info("backup_send ok mode=%s files=%d skipped=%d", self.mode, len(sent_names), len(skipped))
            return {"status": "ok", "sent": sent_names, "skipped": [n for n, _ in skipped]}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("backup_send failed: %s", type(exc).__name__)
            if record_state:
                state = self._load_state()
                state["failed_at"] = ts
                self._save_state(state)
            if self.notify_admins is not None:
                try:
                    await self.notify_admins(f"⚠️ Не удалось отправить резервную копию в Telegram ({type(exc).__name__}).")
                except Exception:
                    log.exception("backup_send: не удалось уведомить админов")
            return {"status": "failed", "error": type(exc).__name__, "sent": [], "skipped": []}
        finally:
            self._busy = False

    async def run_if_due(self, now: float | None = None) -> dict[str, Any] | None:
        if not self.is_due(now):
            return None
        return await self.deliver(now=now, record_state=True)
