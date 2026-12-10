from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path

import aiohttp
from aiohttp import web
import pytest

from mini_agent_runner.egress_proxy import EgressProxyServer, is_public_ip


@pytest.mark.parametrize(
    "ip,expected_public",
    [
        ("1.1.1.1", True),
        ("8.8.8.8", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("172.16.5.4", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("0.0.0.0", False),
        ("::1", False),
        ("fc00::1", False),
        ("fe80::1", False),
        ("::ffff:127.0.0.1", False),
        ("::ffff:192.168.0.10", False),
    ],
)
def test_is_public_ip(ip: str, expected_public: bool) -> None:
    ok, reason = is_public_ip(ip)
    assert ok is expected_public
    if expected_public:
        assert reason is None
    else:
        assert reason is not None


async def test_egress_proxy_blocks_private_and_loopback_by_default(tmp_path: Path) -> None:
    log_path = tmp_path / "egress_block.jsonl"
    proxy = EgressProxyServer(log_path=log_path)
    await proxy.start()
    try:
        # Plain HTTP to loopback must be blocked with 403
        async with aiohttp.ClientSession() as client:
            async with client.get(
                "http://127.0.0.1:9999/secret/path",
                proxy=proxy.proxy_url,
            ) as r:
                assert r.status == 403

        # Raw HTTPS CONNECT to RFC1918 / link-local must be blocked with 403
        for target in ("127.0.0.1:443", "10.0.0.1:443", "169.254.169.254:80", "100.64.0.1:443"):
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii"))
            await writer.drain()
            status_line = (await reader.readline()).decode("ascii")
            assert "403" in status_line
            writer.close()
            await writer.wait_closed()
    finally:
        await proxy.stop()

    records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 5
    assert all(rec["allowed"] is False for rec in records)
    assert all(rec["status_code"] == 403 for rec in records)
    # Verify URL path is NOT logged (address/port logging only)
    assert "/secret/path" not in log_path.read_text(encoding="utf-8")


async def test_egress_proxy_http_and_connect_relay_and_logging(tmp_path: Path) -> None:
    async def handle_remote(_req: web.Request) -> web.Response:
        return web.Response(text="hello-from-remote")

    app = web.Application()
    app.router.add_get("/sensitive-query-path", handle_remote)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server and site._server.sockets
    http_port = int(site._server.sockets[0].getsockname()[1])

    async def echo_handler(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        data = await r.read(1024)
        if data:
            w.write(b"ECHO:" + data)
            await w.drain()
        w.close()
        await w.wait_closed()

    echo_srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
    assert echo_srv.sockets
    echo_port = int(echo_srv.sockets[0].getsockname()[1])

    log_path = tmp_path / "egress_allow.jsonl"
    proxy = EgressProxyServer(log_path=log_path, allow_private_ips=True)
    await proxy.start()
    try:
        # 1. Plain HTTP forwarding
        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://127.0.0.1:{http_port}/sensitive-query-path?token=xyz",
                proxy=proxy.proxy_url,
            ) as r:
                assert r.status == 200
                assert await r.text() == "hello-from-remote"

        # 2. CONNECT tunnel forwarding
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        writer.write(
            f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1:{echo_port}\r\n\r\n".encode(
                "ascii"
            )
        )
        await writer.drain()
        resp_line = (await reader.readline()).decode("ascii")
        assert "200" in resp_line
        # Consume blank header terminator line
        assert (await reader.readline()) == b"\r\n"

        writer.write(b"ping-tunnel")
        await writer.drain()
        writer.write_eof()
        echoed = await reader.read()
        assert echoed == b"ECHO:ping-tunnel"
        writer.close()
        await writer.wait_closed()
    finally:
        await proxy.stop()
        echo_srv.close()
        await echo_srv.wait_closed()
        await runner.cleanup()

    log_text = log_path.read_text(encoding="utf-8")
    records = [json.loads(ln) for ln in log_text.splitlines()]
    assert len(records) == 2
    assert records[0]["method"] == "GET"
    assert records[0]["dest_host"] == "127.0.0.1"
    assert records[0]["dest_port"] == http_port
    assert records[0]["allowed"] is True
    assert records[0]["status_code"] == 200
    assert records[0]["bytes_tx"] > 0 and records[0]["bytes_rx"] > 0

    assert records[1]["method"] == "CONNECT"
    assert records[1]["dest_host"] == "127.0.0.1"
    assert records[1]["dest_port"] == echo_port
    assert records[1]["allowed"] is True
    assert records[1]["status_code"] == 200
    assert records[1]["bytes_tx"] == len(b"ping-tunnel")
    assert records[1]["bytes_rx"] == len(b"ECHO:ping-tunnel")

    # Ensure paths, query strings, and payloads never leak into egress.jsonl
    assert "sensitive-query-path" not in log_text
    assert "token=xyz" not in log_text
    assert "ping-tunnel" not in log_text


async def test_egress_proxy_orders_ipv4_first_and_rejects_mixed_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy = EgressProxyServer(log_path=tmp_path / "egress_dns.jsonl")
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo_dual(host, port, **kwargs):
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1111", port, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", port)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo_dual)
    ips, reason = await proxy._resolve_and_validate("dual.example", 80)
    assert reason is None
    assert ips == ["1.1.1.1", "2606:4700:4700::1111"]

    async def fake_getaddrinfo_mixed_private(host, port, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", port)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port)),
        ]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo_mixed_private)
    ips_bad, reason_bad = await proxy._resolve_and_validate("rebind.example", 80)
    assert reason_bad == "private_ip"
    assert ips_bad == ["10.0.0.5"]


async def test_egress_proxy_multi_ip_connect_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def handle_ok(_req: web.Request) -> web.Response:
        return web.Response(text="fallback-ok")

    app = web.Application()
    app.router.add_get("/ok", handle_ok)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server and site._server.sockets
    http_port = int(site._server.sockets[0].getsockname()[1])

    proxy = EgressProxyServer(log_path=tmp_path / "egress_fb.jsonl", allow_private_ips=True)
    await proxy.start()
    try:
        real_open = asyncio.open_connection
        attempted: list[str] = []

        async def fake_open_connection(host: str, port: int, *args, **kwargs):
            attempted.append(host)
            if host == "192.0.2.1":
                raise OSError(101, "Network is unreachable")
            return await real_open(host, port, *args, **kwargs)

        async def fake_resolve(_host: str, _port: int):
            return ["192.0.2.1", "127.0.0.1"], None

        monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
        monkeypatch.setattr(proxy, "_resolve_and_validate", fake_resolve)

        async with aiohttp.ClientSession() as client:
            async with client.get(
                f"http://multi.example:{http_port}/ok",
                proxy=proxy.proxy_url,
            ) as r:
                assert r.status == 200
                assert await r.text() == "fallback-ok"
        assert attempted == ["192.0.2.1", "127.0.0.1"]
    finally:
        await proxy.stop()
        await runner.cleanup()

    records = [json.loads(ln) for ln in (tmp_path / "egress_fb.jsonl").read_text().splitlines()]
    assert len(records) == 1
    assert records[0]["resolved_ip"] == "127.0.0.1"
    assert records[0]["status_code"] == 200
