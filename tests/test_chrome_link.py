"""Проверки закрытого канала без запуска SSH-сервера и подключения к сети."""
import configparser
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from avia.config import ChromeWorker

DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "chrome-link"


def test_reverse_link_matches_both_sockets():
    units = configparser.ConfigParser(interpolation=None)
    for name in ("avia-chrome-worker.socket", "avia-chrome-link.service.in"):
        units.read_string((DEPLOY / name).read_text())

    node = ChromeWorker("bulgaria", "unix:bulgaria", ("city_travel", "ttravel"))
    worker = units["Socket"]
    link = units["Service"]
    args = shlex.split(link["ExecStart"].replace("\\\n", " "))
    assert args.count("-R") == 1
    assert args[args.index("-R") + 1] == f"{node.socket_path}:{worker['ListenStream']}"
    assert worker["ListenStream"].startswith("/run/avia-chrome-worker/")
    assert worker["SocketGroup"] == link["User"] == "avia-chrome-link"
    assert worker["SocketMode"] == "0660" and worker["MaxConnections"] == "1"
    assert "ExitOnForwardFailure=yes" in args and "StrictHostKeyChecking=yes" in args
    assert link["Restart"] == "always"


def test_openssh_allows_reverse_unix_socket_but_no_tcp_or_shell(tmp_path):
    sshd, keygen = shutil.which("sshd"), shutil.which("ssh-keygen")
    if not sshd or not keygen:
        pytest.skip("нужны утилиты OpenSSH")
    key = str(tmp_path / "host")
    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", key], check=True, timeout=10)
    # -T выводит эффективные правила Match без открытия порта.
    result = subprocess.run(
        [sshd, "-T", "-h", key, "-f", str(DEPLOY / "coordinator.sshd"),
         "-C", "user=avia-chrome-link,host=test,addr=192.0.2.1"],
        check=False, text=True, capture_output=True, timeout=10, env={"LC_ALL": "C"},
    )
    if "Missing privilege separation directory" in result.stderr:
        pytest.skip("для проверки sshd нужен системный каталог запуска")
    assert result.returncode == 0, result.stderr
    rules = set(result.stdout.splitlines())
    # В OpenSSH 9.6 одного AllowStreamLocalForwarding недостаточно.
    required = {
        "allowtcpforwarding remote", "allowstreamlocalforwarding remote",
        "permitlisten none", "permitopen none", "gatewayports no", "maxsessions 0",
        "authenticationmethods publickey", "allowagentforwarding no", "permittty no",
        "streamlocalbindunlink yes", "streamlocalbindmask 0117",
    }
    assert not required - rules, required - rules
