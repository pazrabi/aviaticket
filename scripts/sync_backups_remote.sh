#!/usr/bin/env bash
# Копирует ВСЕ резервные копии (включая тяжёлый history.sqlite.gz) с основного сервера на резервный.
# Настройка через окружение или /etc/default/avia-backup-sync:
#   BACKUP_SRC_DIR=/home/avia/avia-bot/state/backups
#   BACKUP_REMOTE_DEST=user@backup-host:/path/to/avia-backups/
#   BACKUP_SSH_KEY=/home/avia/.ssh/backup_ed25519
#   BACKUP_REMOTE_PORT=22
#   HEALTHCHECK_BACKUP_URL=https://hc-ping.com/...   (необязательно)
set -euo pipefail

SRC_DIR="${BACKUP_SRC_DIR:-/home/avia/avia-bot/state/backups}"
DEST="${BACKUP_REMOTE_DEST:-}"
KEY="${BACKUP_SSH_KEY:-}"
PORT="${BACKUP_REMOTE_PORT:-22}"
HC_URL="${HEALTHCHECK_BACKUP_URL:-}"

if [[ -z "$DEST" ]]; then
  echo "BACKUP_REMOTE_DEST не задан — выгрузка на второй сервер пропущена" >&2
  exit 1
fi
if [[ ! -d "$SRC_DIR" ]]; then
  echo "Каталог бэкапов не найден: $SRC_DIR" >&2
  exit 1
fi

SSH_CMD=(ssh -p "$PORT" -o BatchMode=yes -o ConnectTimeout=20)
if [[ -n "$KEY" ]]; then
  SSH_CMD+=(-i "$KEY")
fi

# Без --delete: случайная чистка на основном сервере не удалит старые копии на резервном.
rsync -az --partial \
  --include='*.sqlite.gz' \
  --exclude='*' \
  -e "${SSH_CMD[*]}" \
  "${SRC_DIR%/}/" "$DEST"

if [[ -n "$HC_URL" ]]; then
  curl -fsS -m 10 --retry 2 "$HC_URL" >/dev/null || true
fi
