"""Address/port-logging HTTP + HTTPS CONNECT egress proxy blocking private/LAN IPs."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
BENCHMARK_NETWORK = ipaddress.ip_network("198.18.0.0/15")


def is_public_ip(ip_str: str) -> tuple[bool, Optional[str]]:
    """Return (True, None) iff ip_str is a strictly public global unicast IP."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False, "invalid_ip"

    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped

    if addr.is_loopback:
        return False, "loopback_ip"
    if addr.is_link_local:
        return False, "link_local_ip"
    if addr.is_multicast:
        return False, "multicast_ip"
    if addr.is_unspecified:
        return False, "unspecified_ip"
    if isinstance(addr, ipaddress.IPv4Address) and addr in CGNAT_NETWORK:
        return False, "cgnat_ip"
    if isinstance(addr, ipaddress.IPv4Address) and addr in BENCHMARK_NETWORK:
        return False, "benchmark_private_ip"
    if addr.is_private:
        return False, "private_ip"
    if addr.is_reserved:
        return False, "reserved_ip"
    if not addr.is_global:
        return False, "non_global_ip"
    return True, None


def _parse_host_port(authority: str, default_port: int) -> tuple[str, int]:
    authority = authority.strip()
    if not authority:
        raise ValueError("empty authority")
    if authority.startswith("["):
        end = authority.find("]")
        if end == -1:
            raise ValueError("unclosed IPv6 literal")
        host = authority[1:end]
        rest = authority[end + 1 :]
        if rest.startswith(":"):
            port = int(rest[1:])
        elif not rest:
            port = default_port
        else:
            raise ValueError("malformed IPv6 authority")
    elif ":" in authority:
        host, port_s = authority.rsplit(":", 1)
        port = int(port_s)
    else:
        host = authority
        port = default_port
    if not host or not (1 <= port <= 65535):
        raise ValueError("invalid host or port")
    return host, port


async def _read_headers(reader: asyncio.StreamReader, max_bytes: int = 65536) -> bytes:
    buf = bytearray()
    while True:
        line = await reader.readline()
        if not line:
            break
        buf.extend(line)
        if len(buf) > max_bytes:
            raise ValueError("HTTP header section too large")
        if line in (b"\r\n", b"\n"):
            break
    return bytes(buf)


def _parse_http_headers(header_blob: bytes) -> tuple[str, list[tuple[str, str]]]:
    lines = header_blob.split(b"\n")
    request_line = lines[0].rstrip(b"\r").decode("latin-1")
    headers: list[tuple[str, str]] = []
    for raw in lines[1:]:
        raw = raw.rstrip(b"\r")
        if not raw:
            break
        if b":" not in raw:
            continue
        k, v = raw.split(b":", 1)
        headers.append((k.decode("latin-1").strip(), v.decode("latin-1").strip()))
    return request_line, headers


async def _send_http_error(
    writer: asyncio.StreamWriter, status: int, reason: str, message: str
) -> None:
    body = (message + "\n").encode("utf-8")
    resp = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("ascii") + body
    writer.write(resp)
    await writer.drain()


class EgressProxyServer:
    """Async HTTP + HTTPS CONNECT proxy logging only destination host/port/IP/bytes.

    Resolves DNS on the host and rejects connections if ANY resolved IP is non-public
    (loopback, RFC1918, CGNAT, link-local, ULA, multicast, reserved), then connects
    directly to validated IPs (trying IPv4 before IPv6 with fallback) to prevent
    DNS rebinding and avoid IPv6-unreachable stalls on IPv4-only hosts.
    """

    def __init__(
        self,
        log_path: Path,
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        connect_timeout: float = 20.0,
        allow_private_ips: bool = False,
    ) -> None:
        self.log_path = Path(log_path)
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.connect_timeout = connect_timeout
        self.allow_private_ips = allow_private_ips

        self._log_lock = asyncio.Lock()
        self._log_fp: Optional[Any] = None
        self._server: Optional[asyncio.base_events.Server] = None
        self._actual_port: Optional[int] = None
        self._active_tasks: set[asyncio.Task[Any]] = set()

    @property
    def port(self) -> int:
        if self._actual_port is None:
            raise RuntimeError("EgressProxyServer has not been started")
        return self._actual_port

    @property
    def proxy_url(self) -> str:
        return f"http://{self.bind_host}:{self.port}"

    async def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fp = self.log_path.open("a", encoding="utf-8")
        self._server = await asyncio.start_server(
            self._on_client,
            host=self.bind_host,
            port=self.bind_port,
        )
        sockets = self._server.sockets or []
        if not sockets:
            raise RuntimeError("Failed to determine bound port for EgressProxyServer")
        self._actual_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        for task in list(self._active_tasks):
            task.cancel()
        if self._active_tasks:
            await asyncio.gather(*self._active_tasks, return_exceptions=True)
            self._active_tasks.clear()
        if self._log_fp is not None:
            self._log_fp.flush()
            self._log_fp.close()
            self._log_fp = None

    async def _write_log(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        async with self._log_lock:
            if self._log_fp is not None:
                self._log_fp.write(line + "\n")
                self._log_fp.flush()

    def _on_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.create_task(self._handle_client(reader, writer))
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)

    async def _resolve_and_validate(
        self, host: str, port: int
    ) -> tuple[list[str], Optional[str]]:
        """Resolve host:port and verify ALL returned IPs are public (unless overridden).

        Returns: (ordered_ips, block_reason_or_error). IPv4 records are ordered
        ahead of IPv6 so dual-stack hosts without IPv6 routing connect cleanly.
        """
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=self.connect_timeout,
            )
        except Exception as exc:
            return [], f"dns_error:{type(exc).__name__}"

        ips_v4: list[str] = []
        ips_v6: list[str] = []
        seen: set[str] = set()
        for family, _type, _proto, _canon, sockaddr in infos:
            ip = sockaddr[0]
            if ip in seen:
                continue
            seen.add(ip)
            if family == socket.AF_INET:
                ips_v4.append(ip)
            else:
                ips_v6.append(ip)

        ips = ips_v4 + ips_v6
        if not ips:
            return [], "dns_no_records"

        if not self.allow_private_ips:
            for ip in ips:
                ok, reason = is_public_ip(ip)
                if not ok:
                    return [ip], reason or "blocked_ip"

        return ips, None

    async def _connect_validated(
        self, ips: list[str], port: int
    ) -> tuple[str, asyncio.StreamReader, asyncio.StreamWriter]:
        """Try each pre-validated IP in order and return the first established connection."""
        deadline = time.monotonic() + self.connect_timeout
        last_exc: Optional[Exception] = None
        remaining_ips = len(ips)
        for ip in ips:
            rem_total = deadline - time.monotonic()
            if rem_total <= 0:
                break
            per_try = (
                rem_total
                if remaining_ips == 1
                else min(rem_total, max(2.0, rem_total / remaining_ips))
            )
            remaining_ips -= 1
            try:
                rem_reader, rem_writer = await asyncio.wait_for(
                    asyncio.open_connection(ip, port),
                    timeout=per_try,
                )
                return ip, rem_reader, rem_writer
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc
        raise TimeoutError("Timed out connecting to destination")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        t0 = time.monotonic()
        ts_start = datetime.now(timezone.utc).isoformat()
        method = "UNKNOWN"
        dest_host = ""
        dest_port = 0
        resolved_ip: Optional[str] = None
        allowed = False
        block_reason: Optional[str] = None
        status_code: Optional[int] = None
        bytes_tx = 0
        bytes_rx = 0
        error_msg: Optional[str] = None

        try:
            header_blob = await asyncio.wait_for(
                _read_headers(reader), timeout=self.connect_timeout
            )
            if not header_blob:
                return
            request_line, headers = _parse_http_headers(header_blob)
            parts = request_line.split(" ")
            if len(parts) != 3:
                status_code = 400
                error_msg = "malformed_request_line"
                await _send_http_error(writer, 400, "Bad Request", "Malformed HTTP request line")
                return

            method, target, version = parts
            method_upper = method.upper()
            method = method_upper

            if method_upper == "CONNECT":
                try:
                    dest_host, dest_port = _parse_host_port(target, 443)
                except ValueError as exc:
                    status_code = 400
                    error_msg = f"invalid_connect_target:{exc}"
                    await _send_http_error(writer, 400, "Bad Request", "Invalid CONNECT target")
                    return

                ips, reason = await self._resolve_and_validate(dest_host, dest_port)
                if reason is not None:
                    resolved_ip = ips[0] if ips else None
                    if reason.startswith("dns_"):
                        status_code = 502
                        error_msg = reason
                        await _send_http_error(writer, 502, "Bad Gateway", f"DNS resolution failed: {reason}")
                    else:
                        status_code = 403
                        block_reason = reason
                        await _send_http_error(
                            writer, 403, "Forbidden", f"Destination blocked by egress policy ({reason})"
                        )
                    return

                allowed = True
                resolved_ip = ips[0]
                try:
                    resolved_ip, rem_reader, rem_writer = await self._connect_validated(
                        ips, dest_port
                    )
                except Exception as exc:
                    status_code = 502
                    error_msg = f"connect_failed:{type(exc).__name__}:{exc}"
                    await _send_http_error(writer, 502, "Bad Gateway", "Upstream connection failed")
                    return

                try:
                    status_code = 200
                    writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    await writer.drain()

                    bytes_tx, bytes_rx = await self._pipe_bidirectional(
                        reader, writer, rem_reader, rem_writer
                    )
                finally:
                    rem_writer.close()
                    try:
                        await rem_writer.wait_closed()
                    except Exception:
                        pass
                return

            # Plain HTTP proxy request
            parsed = urlsplit(target)
            if parsed.scheme and parsed.scheme.lower() != "http":
                status_code = 400
                error_msg = f"unsupported_scheme:{parsed.scheme}"
                await _send_http_error(writer, 400, "Bad Request", "Only HTTP scheme is supported")
                return

            host_header = next((v for k, v in headers if k.lower() == "host"), "")
            authority = parsed.netloc or host_header
            try:
                dest_host, dest_port = _parse_host_port(authority, 80)
            except ValueError as exc:
                status_code = 400
                error_msg = f"invalid_http_host:{exc}"
                await _send_http_error(writer, 400, "Bad Request", "Invalid destination host")
                return

            ips, reason = await self._resolve_and_validate(dest_host, dest_port)
            if reason is not None:
                resolved_ip = ips[0] if ips else None
                if reason.startswith("dns_"):
                    status_code = 502
                    error_msg = reason
                    await _send_http_error(writer, 502, "Bad Gateway", f"DNS resolution failed: {reason}")
                else:
                    status_code = 403
                    block_reason = reason
                    await _send_http_error(
                        writer, 403, "Forbidden", f"Destination blocked by egress policy ({reason})"
                    )
                return

            allowed = True
            resolved_ip = ips[0]
            try:
                resolved_ip, rem_reader, rem_writer = await self._connect_validated(
                    ips, dest_port
                )
            except Exception as exc:
                status_code = 502
                error_msg = f"connect_failed:{type(exc).__name__}:{exc}"
                await _send_http_error(writer, 502, "Bad Gateway", "Upstream connection failed")
                return

            try:
                origin_path = parsed.path or "/"
                if parsed.query:
                    origin_path = f"{origin_path}?{parsed.query}"

                out_lines = [f"{method_upper} {origin_path} {version}"]
                has_host = False
                content_length: Optional[int] = None
                is_chunked = False
                for k, v in headers:
                    kl = k.lower()
                    if kl in ("proxy-connection", "proxy-authorization", "connection"):
                        continue
                    if kl == "host":
                        has_host = True
                    elif kl == "content-length":
                        try:
                            content_length = int(v)
                        except ValueError:
                            content_length = None
                    elif kl == "transfer-encoding" and "chunked" in v.lower():
                        is_chunked = True
                    out_lines.append(f"{k}: {v}")
                if not has_host:
                    host_val = dest_host if dest_port == 80 else f"{dest_host}:{dest_port}"
                    out_lines.append(f"Host: {host_val}")
                out_lines.append("Connection: close")
                head_bytes = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")
                rem_writer.write(head_bytes)
                await rem_writer.drain()
                bytes_tx += len(head_bytes)

                # Forward request body if present
                if is_chunked:
                    bytes_tx += await self._forward_chunked_body(reader, rem_writer)
                elif content_length and content_length > 0:
                    remaining = content_length
                    while remaining > 0:
                        chunk = await reader.read(min(65536, remaining))
                        if not chunk:
                            break
                        rem_writer.write(chunk)
                        await rem_writer.drain()
                        bytes_tx += len(chunk)
                        remaining -= len(chunk)

                # Relay upstream HTTP response back to client and capture status code
                first_line = await rem_reader.readline()
                if first_line:
                    try:
                        status_parts = first_line.decode("latin-1").strip().split(" ")
                        if len(status_parts) >= 2:
                            status_code = int(status_parts[1])
                    except Exception:
                        status_code = None
                    writer.write(first_line)
                    await writer.drain()
                    bytes_rx += len(first_line)
                    while True:
                        chunk = await rem_reader.read(65536)
                        if not chunk:
                            break
                        writer.write(chunk)
                        await writer.drain()
                        bytes_rx += len(chunk)
            finally:
                rem_writer.close()
                try:
                    await rem_writer.wait_closed()
                except Exception:
                    pass
        except asyncio.CancelledError:
            error_msg = "cancelled"
            raise
        except Exception as exc:
            error_msg = f"{type(exc).__name__}:{exc}"
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            if dest_host or error_msg:
                await self._write_log(
                    {
                        "timestamp_start": ts_start,
                        "timestamp_end": datetime.now(timezone.utc).isoformat(),
                        "duration_s": round(time.monotonic() - t0, 4),
                        "method": method,
                        "dest_host": dest_host,
                        "dest_port": dest_port,
                        "resolved_ip": resolved_ip,
                        "allowed": allowed,
                        "block_reason": block_reason,
                        "status_code": status_code,
                        "bytes_tx": bytes_tx,
                        "bytes_rx": bytes_rx,
                        "error": error_msg,
                    }
                )

    @staticmethod
    async def _forward_chunked_body(
        reader: asyncio.StreamReader, rem_writer: asyncio.StreamWriter
    ) -> int:
        total = 0
        while True:
            size_line = await reader.readline()
            if not size_line:
                break
            rem_writer.write(size_line)
            total += len(size_line)
            size_token = size_line.split(b";", 1)[0].strip()
            chunk_size = int(size_token, 16)
            if chunk_size == 0:
                while True:
                    trailer = await reader.readline()
                    if not trailer:
                        break
                    rem_writer.write(trailer)
                    total += len(trailer)
                    if trailer in (b"\r\n", b"\n"):
                        break
                await rem_writer.drain()
                break
            data = await reader.readexactly(chunk_size + 2)
            rem_writer.write(data)
            await rem_writer.drain()
            total += len(data)
        return total

    @staticmethod
    async def _pipe_bidirectional(
        c_reader: asyncio.StreamReader,
        c_writer: asyncio.StreamWriter,
        r_reader: asyncio.StreamReader,
        r_writer: asyncio.StreamWriter,
    ) -> tuple[int, int]:
        async def copy_stream(
            src: asyncio.StreamReader, dst: asyncio.StreamWriter
        ) -> int:
            count = 0
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
                    count += len(data)
                if dst.can_write_eof():
                    dst.write_eof()
            except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, OSError):
                pass
            return count

        tx_task = asyncio.create_task(copy_stream(c_reader, r_writer))
        rx_task = asyncio.create_task(copy_stream(r_reader, c_writer))
        tx_bytes, rx_bytes = await asyncio.gather(tx_task, rx_task)
        return tx_bytes, rx_bytes
