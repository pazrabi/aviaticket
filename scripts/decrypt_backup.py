#!/usr/bin/env python3
"""Генерация ключей и расшифровка резервных копий Aviaticket (формат AVBK1).

Примеры:
  python3 scripts/decrypt_backup.py --gen-keypair
  python3 scripts/decrypt_backup.py users-20261225-0402.sqlite.gz.enc ~/.avia-backup.priv users.sqlite.gz
"""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from avia import backup_crypto  # noqa: E402


def main(argv: list[str]) -> int:
    if argv == ["--gen-keypair"]:
        pub, priv = backup_crypto.generate_keypair()
        print(f"BACKUP_PUBLIC_KEY={pub}")
        print(f"PRIVATE_KEY={priv}")
        print("\nПоложите BACKUP_PUBLIC_KEY в /home/avia/avia-bot/.env на сервере.")
        print("PRIVATE_KEY сохраните ТОЛЬКО у себя (например, в ~/.avia-backup.priv с правами 600).")
        return 0
    if len(argv) != 3:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    enc_path = Path(argv[0])
    key_arg = argv[1]
    out_path = Path(argv[2])
    priv_key = Path(key_arg).read_text(encoding="utf-8").strip() if Path(key_arg).is_file() else key_arg.strip()
    data = backup_crypto.decrypt_bytes(enc_path.read_bytes(), priv_key)
    out_path.write_bytes(data)
    print(f"OK: {out_path} ({len(data)} байт)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
