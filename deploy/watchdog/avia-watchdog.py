#!/usr/bin/env python3
"""Independent watchdog running on Bulgaria (104.152.48.201) monitoring Moscow avia-bot."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time
import urllib.parse
import urllib.request

STATE_FILE = Path("/var/lib/avia-watchdog/state.json")
ENV_FILE = Path("/etc/avia-watchdog/telegram.env")
HOST = "avia-watch@31.57.19.206"
KEY = "/etc/avia-watchdog/id_ed25519"
KNOWN = "/etc/avia-watchdog/known_hosts"

MAX_HEARTBEAT_AGE_S = 900.0   # 15 мин
MAX_DISK_PCT = 90.0
MAX_BACKUP_AGE_H = 28.0
MIN_PHONE_RUNS_FOR_ALERT = 4
FAILS_TO_ALERT = 2
REPEAT_ALERT_S = 6 * 3600.0


def load_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def send_tg(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
        if not body.get("ok"):
            raise RuntimeError(body.get("description", "tg error"))


def evaluate_problems(data: dict) -> list[str]:
    problems: list[str] = []
    if not data.get("active"):
        problems.append(f"служба avia-bot не active ({data.get('state')})")

    hb = data.get("heartbeat_age_s")
    if hb is None or hb > MAX_HEARTBEAT_AGE_S:
        mins = f"{int(hb // 60)} мин" if isinstance(hb, (int, float)) else "нет данных"
        problems.append(f"бот не отмечался {mins} (возможно, завис)")

    disk = data.get("disk_pct")
    if isinstance(disk, (int, float)) and disk >= MAX_DISK_PCT:
        problems.append(f"диск Москвы заполнен на {disk}% (свободно {data.get('disk_free_gb')} ГБ)")

    bk = data.get("backup_age_h")
    if bk is None or bk > MAX_BACKUP_AGE_H:
        age = f"{bk} ч" if isinstance(bk, (int, float)) else "нет"
        problems.append(f"свежий бэкап отсутствует ({age})")

    sockets = data.get("sockets") or {}
    dead_sockets = sorted(name for name, ok in sockets.items() if not ok)
    if dead_sockets:
        problems.append(f"недоступны сокеты: {', '.join(dead_sockets)}")

    active_phones = data.get("active_phones") or []
    devices_2h = data.get("devices_2h") or {}
    if active_phones:
        phone_runs = [devices_2h.get(p, {"runs": 0, "ok": 0, "captcha": 0}) for p in active_phones]
        total_runs = sum(s.get("runs", 0) for s in phone_runs)
        total_ok = sum(s.get("ok", 0) for s in phone_runs)
        total_cap = sum(s.get("captcha", 0) for s in phone_runs)
        if total_runs >= MIN_PHONE_RUNS_FOR_ALERT and total_ok == 0:
            problems.append(
                f"все активные телефоны ({', '.join(active_phones)}) 0/{total_runs} ok за 2 ч "
                f"(капч: {total_cap})"
            )
    return problems


def probe() -> tuple[dict | None, list[str]]:
    cmd = [
        "ssh", "-i", KEY, "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ConnectTimeout=12", "-o", f"UserKnownHostsFile={KNOWN}",
        "-o", "StrictHostKeyChecking=yes", HOST, "status",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=25)
    if res.returncode != 0:
        return None, [f"Москва недоступна по SSH (код {res.returncode})"]
    try:
        data = json.loads(res.stdout.strip())
    except Exception:
        return None, ["Неверный ответ проверки с Москвы"]
    return data, evaluate_problems(data)


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "ok", "fail_count": 0, "last_alert_at": 0.0}


def save_state(st: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st), encoding="utf-8")
    tmp.replace(STATE_FILE)


def main() -> int:
    env = load_env()
    token = env.get("TG_BOT_TOKEN", "")
    chat_id = env.get("TG_CHAT_ID", "")
    if not token or not chat_id:
        print("Missing TG_BOT_TOKEN or TG_CHAT_ID", file=sys.stderr)
        return 1

    now = time.time()
    data, problems = probe()

    if "--test" in sys.argv:
        if problems:
            msg = "⚠️ Тест мониторинга Aviaticket (Болгария → Москва):\n" + "\n".join(f"• {p}" for p in problems)
        else:
            socks = data.get("sockets") or {}
            sock_str = ", ".join(f"{k} ✅" if v else f"{k} ❌" for k, v in sorted(socks.items()))
            phones = data.get("active_phones") or []
            devs = data.get("devices_2h") or {}
            ph_lines = ", ".join(
                f"{p} {devs.get(p, {}).get('ok', 0)}/{devs.get(p, {}).get('runs', 0)}"
                for p in phones
            ) or "нет"
            msg = (
                "✅ Расширенный мониторинг Aviaticket (Болгария → Москва, каждые 5 мин):\n"
                f"• avia-bot: active (пульс {int(data.get('heartbeat_age_s') or 0)} с назад)\n"
                f"• диск Москвы: {data.get('disk_pct')}% (свободно {data.get('disk_free_gb')} ГБ)\n"
                f"• свежий бэкап: {data.get('backup_age_h')} ч назад\n"
                f"• сокеты: {sock_str}\n"
                f"• телефоны за 2 ч (ok/всего): {ph_lines}"
            )
        send_tg(token, chat_id, msg)
        print("TEST_SENT_OK", json.dumps(data))
        return 0

    st = load_state()
    if problems:
        st["fail_count"] = int(st.get("fail_count", 0)) + 1
        if st["fail_count"] >= FAILS_TO_ALERT:
            should_send = (
                st.get("status") != "bad"
                or (now - float(st.get("last_alert_at", 0.0))) >= REPEAT_ALERT_S
            )
            if should_send:
                text = "🚨 Aviaticket · проблема на Москве:\n" + "\n".join(f"• {p}" for p in problems)
                send_tg(token, chat_id, text)
                st["status"] = "bad"
                st["last_alert_at"] = now
        save_state(st)
        print("ALERT_CHECK_BAD", problems)
    else:
        if st.get("status") == "bad":
            send_tg(
                token,
                chat_id,
                f"✅ Aviaticket · Москва и ферма снова в норме (пульс {int(data.get('heartbeat_age_s') or 0)} с, диск {data.get('disk_pct')}%)",
            )
        st["status"] = "ok"
        st["fail_count"] = 0
        st["last_ok_at"] = now
        save_state(st)
        print("ALERT_CHECK_OK", json.dumps(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
