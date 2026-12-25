"""pytest plugin for release 4: nothing leaves the Mac; every attempt is refused and listed with its test.

Loaded with `-p nonet_rel4` before collection. Only loopback is allowed (localhost, 127.0.0.0/8, ::1).
Three layers, each refuses on its own:

1. httpx transports (HTTPTransport.handle_request, AsyncHTTPTransport.handle_async_request): a request
   to any host that is not loopback is refused before a connection, whether httpx would go direct or
   through a proxy. Needed because httpx reads the macOS system proxy (urllib.request.getproxies ->
   127.0.0.1:…) even with every *_proxy variable unset, and a proxied request never resolves the
   target host on the Mac.
2. Name resolution (socket.getaddrinfo, gethostbyname, gethostbyname_ex): any name that is not
   loopback and not an IP literal is refused.
3. Socket connect (socket.socket.connect, connect_ex): an address that is not loopback is refused,
   and so is the port of the macOS system proxy on loopback, for clients that skip layers 1 and 2.

Test stubs (MockTransport, ASGITransport, a patched AsyncClient.send) never reach layer 1 and are not
counted. The summary lists every refused attempt with the test that made it.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.parse
import urllib.request

import httpx

LOOPBACK_NAMES = frozenset({"localhost", "localhost.", "ip6-localhost"})
_real_getaddrinfo = socket.getaddrinfo
_real_gethostbyname = socket.gethostbyname
_real_gethostbyname_ex = socket.gethostbyname_ex
_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_handle = httpx.HTTPTransport.handle_request
_real_handle_async = httpx.AsyncHTTPTransport.handle_async_request

refused: list[tuple[str, str, str]] = []  # (layer, what, test)


def _system_proxy_ports() -> frozenset[int]:
    ports = set()
    for url in urllib.request.getproxies().values():
        try:
            port = urllib.parse.urlsplit(url).port
        except ValueError:
            continue
        if port:
            ports.add(port)
    return frozenset(ports)


PROXY_PORTS = _system_proxy_ports()


def _name(host: object) -> str:
    if isinstance(host, bytes):
        return host.decode("ascii", "replace")
    return "" if host is None else str(host)


def _ip(name: str):
    try:
        return ipaddress.ip_address(name.strip("[]").split("%", 1)[0])
    except ValueError:
        return None


def is_loopback(name: str) -> bool:
    if name.lower() in LOOPBACK_NAMES:
        return True
    ip = _ip(name)
    return ip is not None and ip.is_loopback


def _test() -> str:
    return os.environ.get("PYTEST_CURRENT_TEST", "(outside a test)")


def _refuse(layer: str, what: str) -> None:
    refused.append((layer, what, _test()))


def yandex_count() -> int:
    return sum(1 for _, what, _ in refused if "yandex" in what.lower())


def _check_name(name: str) -> None:
    if name and not is_loopback(name) and _ip(name) is None:
        _refuse("dns", name)
        raise socket.gaierror(socket.EAI_NONAME, f"nonet_rel4: {name} refused")


def guarded_getaddrinfo(host, *args, **kwargs):
    _check_name(_name(host))
    return _real_getaddrinfo(host, *args, **kwargs)


def guarded_gethostbyname(host):
    _check_name(_name(host))
    return _real_gethostbyname(host)


def guarded_gethostbyname_ex(host):
    _check_name(_name(host))
    return _real_gethostbyname_ex(host)


def _check_address(sock: socket.socket, address) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple):
        return
    host, port = _name(address[0]), address[1]
    if not is_loopback(host):
        _refuse("connect", f"{host}:{port}")
        raise ConnectionRefusedError(f"nonet_rel4: connect to {host}:{port} refused")
    if port in PROXY_PORTS:
        _refuse("connect", f"system proxy {host}:{port}")
        raise ConnectionRefusedError(f"nonet_rel4: connect to the system proxy {host}:{port} refused")


def guarded_connect(self, address):
    _check_address(self, address)
    return _real_connect(self, address)


def guarded_connect_ex(self, address):
    _check_address(self, address)
    return _real_connect_ex(self, address)


def _check_request(request: httpx.Request) -> None:
    host = request.url.host or ""
    if not is_loopback(host):
        _refuse("httpx", f"{request.method} {request.url.copy_with(query=None)}")
        raise httpx.ConnectError(f"nonet_rel4: {host} refused", request=request)


def guarded_handle(self, request):
    _check_request(request)
    return _real_handle(self, request)


async def guarded_handle_async(self, request):
    _check_request(request)
    return await _real_handle_async(self, request)


socket.getaddrinfo = guarded_getaddrinfo
socket.gethostbyname = guarded_gethostbyname
socket.gethostbyname_ex = guarded_gethostbyname_ex
socket.socket.connect = guarded_connect
socket.socket.connect_ex = guarded_connect_ex
httpx.HTTPTransport.handle_request = guarded_handle
httpx.AsyncHTTPTransport.handle_async_request = guarded_handle_async


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_line(
        f"nonet_rel4: refused {len(refused)} attempt(s), to yandex {yandex_count()}; "
        f"system proxy ports {sorted(PROXY_PORTS)}"
    )
    for layer, what, test in refused:
        terminalreporter.write_line(f"nonet_rel4: {layer} {what} <- {test}")
