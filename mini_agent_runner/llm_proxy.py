"""Budget-enforcing, full-logging LLM proxy for /v1/responses, /v1/models, and /budget."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiohttp
from aiohttp import web

from .budget import BudgetTracker, estimate_tokens

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
}


def _normalize_upstream_root(upstream_url: str) -> str:
    """Normalize upstream URL so /v1/responses and /v1/models append cleanly."""
    url = upstream_url.strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url


def _redact_headers(headers: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in ("authorization", "x-api-key", "proxy-authorization"):
            out[k] = "<redacted>"
        else:
            out[k] = v
    return out


def _extract_usage_dict(obj: Any) -> Optional[tuple[int, int, dict[str, Any]]]:
    """Extract (input_tokens, output_tokens, raw_usage) from a Responses API payload or SSE event."""
    if not isinstance(obj, dict):
        return None

    usage = obj.get("usage")
    if not isinstance(usage, dict) and isinstance(obj.get("response"), dict):
        usage = obj["response"].get("usage")
    if not isinstance(usage, dict):
        return None

    in_tok = usage.get("input_tokens")
    if in_tok is None:
        in_tok = usage.get("prompt_tokens")
    out_tok = usage.get("output_tokens")
    if out_tok is None:
        out_tok = usage.get("completion_tokens")

    if in_tok is None and out_tok is None:
        return None

    return int(in_tok or 0), int(out_tok or 0), usage


def _extract_delta_text(event: Any) -> str:
    """Extract textual delta content from a Responses API SSE event for abort fallback accounting."""
    if not isinstance(event, dict):
        return ""
    parts: list[str] = []
    delta = event.get("delta")
    if isinstance(delta, str):
        parts.append(delta)
    elif isinstance(delta, dict):
        for key in ("text", "arguments", "reasoning", "summary", "content"):
            val = delta.get(key)
            if isinstance(val, str):
                parts.append(val)
    for key in ("text", "arguments"):
        val = event.get(key)
        if isinstance(val, str) and event.get("type", "").endswith(".delta"):
            parts.append(val)
    return "".join(parts)


def _extract_response_output_text(obj: Any) -> str:
    """Best-effort text extraction from a non-streaming response when upstream omits usage."""
    if not isinstance(obj, dict):
        return ""
    pieces: list[str] = []
    out_text = obj.get("output_text")
    if isinstance(out_text, str):
        pieces.append(out_text)
    output = obj.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("arguments"), str):
                pieces.append(item["arguments"])
            for field in ("content", "summary"):
                content = item.get(field)
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and isinstance(block.get("text"), str):
                            pieces.append(block["text"])
    return "".join(pieces)


class LLMProxyServer:
    """Async HTTP proxy for /v1/responses, /v1/models, and /budget with full JSONL logging."""

    def __init__(
        self,
        upstream_url: str,
        budget: BudgetTracker,
        log_path: Path,
        *,
        bind_host: str = "127.0.0.1",
        bind_port: int = 0,
        upstream_api_key: Optional[str] = None,
        max_request_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        self.upstream_root = _normalize_upstream_root(upstream_url)
        self.budget = budget
        self.log_path = Path(log_path)
        self.bind_host = bind_host
        self.bind_port = bind_port
        self.upstream_api_key = upstream_api_key
        self.max_request_bytes = max_request_bytes

        self._log_lock = asyncio.Lock()
        self._log_fp: Optional[Any] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._actual_port: Optional[int] = None

    @property
    def port(self) -> int:
        if self._actual_port is None:
            raise RuntimeError("LLMProxyServer has not been started")
        return self._actual_port

    @property
    def base_url(self) -> str:
        return f"http://{self.bind_host}:{self.port}"

    async def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_fp = self.log_path.open("a", encoding="utf-8")
        self._session = aiohttp.ClientSession(
            auto_decompress=True,
            timeout=aiohttp.ClientTimeout(total=None),
        )

        app = web.Application(client_max_size=self.max_request_bytes)
        app.router.add_get("/budget", self._handle_budget)
        app.router.add_get("/v1/budget", self._handle_budget)
        app.router.add_get("/v1/models", self._handle_models)
        app.router.add_post("/v1/responses", self._handle_responses)
        app.router.add_route("*", "/{tail:.*}", self._handle_unsupported)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.bind_host, self.bind_port)
        await self._site.start()

        sockets = list(self._site._server.sockets) if self._site._server else []
        if not sockets:
            raise RuntimeError("Failed to determine bound port for LLMProxyServer")
        self._actual_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
        if self._session is not None:
            await self._session.close()
            self._session = None
        if self._log_fp is not None:
            self._log_fp.flush()
            self._log_fp.close()
            self._log_fp = None

    async def _write_log(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, default=str)
        async with self._log_lock:
            if self._log_fp is not None:
                self._log_fp.write(line + "\n")
                self._log_fp.flush()

    def _upstream_headers(self, request: web.Request) -> dict[str, str]:
        headers: dict[str, str] = {}
        for k, v in request.headers.items():
            if k.lower() in HOP_BY_HOP_HEADERS:
                continue
            if k.lower() == "accept-encoding":
                continue
            headers[k] = v
        if self.upstream_api_key:
            headers["Authorization"] = f"Bearer {self.upstream_api_key}"
        return headers

    async def _handle_budget(self, request: web.Request) -> web.Response:
        snap = self.budget.snapshot()
        await self._write_log(
            {
                "event": "budget_check",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "method": request.method,
                "path": request.path,
                "status": 200,
                "budget": snap,
            }
        )
        return web.json_response(snap, status=200)

    async def _handle_models(self, request: web.Request) -> web.Response:
        assert self._session is not None
        req_id = uuid.uuid4().hex[:16]
        t0 = time.monotonic()
        ts_start = datetime.now(timezone.utc).isoformat()
        upstream_url = f"{self.upstream_root}/v1/models"
        if request.query_string:
            upstream_url = f"{upstream_url}?{request.query_string}"

        rem_timeout = self.budget.remaining_timeout()
        if rem_timeout is not None and rem_timeout <= 0.0:
            snap = self.budget.snapshot()
            err_body = {
                "error": {
                    "message": "Run timeout exceeded",
                    "type": "rate_limit_error",
                    "code": "budget_exceeded",
                    "reasons": ["timeout_exceeded"],
                    "budget": snap,
                }
            }
            await self._write_log(
                {
                    "event": "models",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "status": 429,
                    "error": "timeout_exceeded",
                    "budget_after": snap,
                }
            )
            return web.json_response(err_body, status=429)

        timeout_s = min(30.0, max(1.0, rem_timeout)) if rem_timeout is not None else 30.0
        try:
            async with self._session.get(
                upstream_url,
                headers=self._upstream_headers(request),
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as up_resp:
                body = await up_resp.read()
                resp_headers = {
                    k: v
                    for k, v in up_resp.headers.items()
                    if k.lower() not in HOP_BY_HOP_HEADERS
                }
                parsed_body: Any
                try:
                    parsed_body = json.loads(body.decode("utf-8"))
                except Exception:
                    parsed_body = body.decode("utf-8", errors="replace")

                await self._write_log(
                    {
                        "event": "models",
                        "request_id": req_id,
                        "timestamp_start": ts_start,
                        "timestamp_end": datetime.now(timezone.utc).isoformat(),
                        "duration_s": round(time.monotonic() - t0, 4),
                        "method": request.method,
                        "path": request.path_qs,
                        "upstream_url": upstream_url,
                        "status": up_resp.status,
                        "response_body": parsed_body,
                    }
                )
                return web.Response(
                    status=up_resp.status,
                    body=body,
                    headers=resp_headers,
                )
        except Exception as exc:
            err_msg = f"Upstream /v1/models request failed: {type(exc).__name__}: {exc}"
            await self._write_log(
                {
                    "event": "models",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "upstream_url": upstream_url,
                    "status": 502,
                    "error": err_msg,
                }
            )
            return web.json_response(
                {
                    "error": {
                        "message": err_msg,
                        "type": "server_error",
                        "code": "upstream_error",
                    }
                },
                status=502,
            )

    async def _handle_responses(self, request: web.Request) -> web.StreamResponse:
        assert self._session is not None
        req_id = uuid.uuid4().hex[:16]
        t0 = time.monotonic()
        ts_start = datetime.now(timezone.utc).isoformat()
        raw_req_bytes = await request.read()

        try:
            req_json = json.loads(raw_req_bytes.decode("utf-8"))
            if not isinstance(req_json, dict):
                raise ValueError("JSON body must be an object")
        except Exception as exc:
            err_msg = f"Invalid JSON body: {exc}"
            await self._write_log(
                {
                    "event": "responses",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "request_headers": _redact_headers(request.headers),
                    "request_body_raw": raw_req_bytes.decode("utf-8", errors="replace"),
                    "status": 400,
                    "error": err_msg,
                }
            )
            return web.json_response(
                {
                    "error": {
                        "message": err_msg,
                        "type": "invalid_request_error",
                        "code": "invalid_json",
                    }
                },
                status=400,
            )

        allowed, max_out_allowance, reasons, snap_before = (
            await self.budget.reserve_request()
        )
        if not allowed:
            err_payload = {
                "error": {
                    "message": f"LLM budget exhausted: {', '.join(reasons)}",
                    "type": "rate_limit_error",
                    "code": "budget_exceeded",
                    "reasons": reasons,
                    "budget": snap_before,
                }
            }
            await self._write_log(
                {
                    "event": "responses",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "request_headers": _redact_headers(request.headers),
                    "request_body": req_json,
                    "status": 429,
                    "rejected_reason": reasons,
                    "budget_after": snap_before,
                }
            )
            return web.json_response(err_payload, status=429)

        forward_body = dict(req_json)
        clamped_max_output_tokens: Optional[int] = None
        if max_out_allowance is not None:
            req_max = forward_body.get("max_output_tokens")
            if isinstance(req_max, int) and not isinstance(req_max, bool) and req_max > 0:
                effective_max = min(req_max, max_out_allowance)
            else:
                effective_max = max_out_allowance
            effective_max = max(1, effective_max)
            if effective_max != req_max:
                clamped_max_output_tokens = effective_max
            forward_body["max_output_tokens"] = effective_max

        forward_bytes = json.dumps(forward_body, ensure_ascii=False).encode("utf-8")
        upstream_url = f"{self.upstream_root}/v1/responses"
        if request.query_string:
            upstream_url = f"{upstream_url}?{request.query_string}"

        up_headers = self._upstream_headers(request)
        up_headers["Content-Type"] = "application/json"

        req_stream = bool(forward_body.get("stream"))
        rem_timeout = self.budget.remaining_timeout()
        up_timeout = (
            aiohttp.ClientTimeout(total=max(1.0, rem_timeout))
            if rem_timeout is not None
            else aiohttp.ClientTimeout(total=None)
        )

        usage_in = 0
        usage_out = 0
        usage_raw: Optional[dict[str, Any]] = None
        usage_estimated = False
        aborted = False
        response_status: Optional[int] = None
        response_headers_logged: dict[str, str] = {}
        response_body_logged: Any = None
        sse_events_logged: Optional[list[Any]] = None
        raw_sse_logged: Optional[str] = None
        error_msg: Optional[str] = None
        usage_committed = False

        try:
            async with self._session.post(
                upstream_url,
                data=forward_bytes,
                headers=up_headers,
                timeout=up_timeout,
            ) as up_resp:
                response_status = up_resp.status
                response_headers_logged = _redact_headers(up_resp.headers)
                resp_headers = {
                    k: v
                    for k, v in up_resp.headers.items()
                    if k.lower() not in HOP_BY_HOP_HEADERS
                }
                content_type = up_resp.headers.get("Content-Type", "").lower()
                is_sse = "text/event-stream" in content_type or (
                    req_stream and up_resp.status == 200
                )

                if is_sse:
                    stream_resp = web.StreamResponse(
                        status=up_resp.status,
                        headers=resp_headers,
                    )
                    await stream_resp.prepare(request)

                    raw_chunks = bytearray()
                    line_buf = bytearray()
                    sse_events: list[Any] = []
                    streamed_text_parts: list[str] = []
                    found_usage: Optional[tuple[int, int, dict[str, Any]]] = None

                    try:
                        async for chunk in up_resp.content.iter_any():
                            if not chunk:
                                continue
                            raw_chunks.extend(chunk)
                            line_buf.extend(chunk)
                            while b"\n" in line_buf:
                                nl_idx = line_buf.index(b"\n")
                                raw_line = bytes(line_buf[:nl_idx]).rstrip(b"\r")
                                del line_buf[: nl_idx + 1]
                                if raw_line.startswith(b"data:"):
                                    payload_str = raw_line[5:].decode(
                                        "utf-8", errors="replace"
                                    ).strip()
                                    if not payload_str or payload_str == "[DONE]":
                                        continue
                                    try:
                                        ev = json.loads(payload_str)
                                    except Exception:
                                        sse_events.append(payload_str)
                                    else:
                                        sse_events.append(ev)
                                        extracted = _extract_usage_dict(ev)
                                        if extracted is not None:
                                            found_usage = extracted
                                        delta_txt = _extract_delta_text(ev)
                                        if delta_txt:
                                            streamed_text_parts.append(delta_txt)
                            try:
                                await stream_resp.write(chunk)
                            except (
                                ConnectionResetError,
                                ConnectionAbortedError,
                                BrokenPipeError,
                                asyncio.CancelledError,
                            ):
                                aborted = True
                                break
                    except (
                        ConnectionResetError,
                        ConnectionAbortedError,
                        BrokenPipeError,
                        asyncio.CancelledError,
                    ):
                        aborted = True

                    # Process any trailing line without newline
                    if line_buf:
                        raw_line = bytes(line_buf).rstrip(b"\r")
                        if raw_line.startswith(b"data:"):
                            payload_str = raw_line[5:].decode(
                                "utf-8", errors="replace"
                            ).strip()
                            if payload_str and payload_str != "[DONE]":
                                try:
                                    ev = json.loads(payload_str)
                                except Exception:
                                    sse_events.append(payload_str)
                                else:
                                    sse_events.append(ev)
                                    extracted = _extract_usage_dict(ev)
                                    if extracted is not None:
                                        found_usage = extracted
                                    delta_txt = _extract_delta_text(ev)
                                    if delta_txt:
                                        streamed_text_parts.append(delta_txt)

                    if not aborted:
                        try:
                            await stream_resp.write_eof()
                        except Exception:
                            aborted = True

                    sse_events_logged = sse_events
                    raw_sse_logged = raw_chunks.decode("utf-8", errors="replace")

                    if found_usage is not None:
                        usage_in, usage_out, usage_raw = found_usage
                        usage_estimated = False
                    elif up_resp.status < 300 or raw_chunks:
                        usage_in = estimate_tokens(forward_bytes)
                        streamed_text = "".join(streamed_text_parts)
                        if streamed_text:
                            usage_out = estimate_tokens(streamed_text)
                        elif raw_chunks:
                            usage_out = estimate_tokens(bytes(raw_chunks))
                        else:
                            usage_out = 0
                        usage_estimated = True

                    snap_after = await self.budget.record_usage(
                        usage_in, usage_out, estimated=usage_estimated
                    )
                    usage_committed = True
                    await self._write_log(
                        {
                            "event": "responses",
                            "request_id": req_id,
                            "timestamp_start": ts_start,
                            "timestamp_end": datetime.now(timezone.utc).isoformat(),
                            "duration_s": round(time.monotonic() - t0, 4),
                            "method": request.method,
                            "path": request.path_qs,
                            "upstream_url": upstream_url,
                            "stream": True,
                            "aborted": aborted,
                            "request_headers": _redact_headers(request.headers),
                            "request_body": req_json,
                            "clamped_max_output_tokens": clamped_max_output_tokens,
                            "status": response_status,
                            "response_headers": response_headers_logged,
                            "sse_events": sse_events_logged,
                            "raw_sse": raw_sse_logged,
                            "usage": {
                                "input_tokens": usage_in,
                                "output_tokens": usage_out,
                                "total_tokens": usage_in + usage_out,
                                "estimated": usage_estimated,
                                "raw": usage_raw,
                            },
                            "budget_after": snap_after,
                            "error": error_msg,
                        }
                    )
                    return stream_resp

                # Non-streaming response
                resp_bytes = await up_resp.read()
                try:
                    parsed_resp = json.loads(resp_bytes.decode("utf-8"))
                except Exception:
                    parsed_resp = None
                    response_body_logged = resp_bytes.decode("utf-8", errors="replace")
                else:
                    response_body_logged = parsed_resp

                found_usage = _extract_usage_dict(parsed_resp)
                if found_usage is not None:
                    usage_in, usage_out, usage_raw = found_usage
                    usage_estimated = False
                elif up_resp.status < 300:
                    usage_in = estimate_tokens(forward_bytes)
                    out_txt = _extract_response_output_text(parsed_resp)
                    usage_out = (
                        estimate_tokens(out_txt)
                        if out_txt
                        else estimate_tokens(resp_bytes)
                    )
                    usage_estimated = True

                snap_after = await self.budget.record_usage(
                    usage_in, usage_out, estimated=usage_estimated
                )
                usage_committed = True
                await self._write_log(
                    {
                        "event": "responses",
                        "request_id": req_id,
                        "timestamp_start": ts_start,
                        "timestamp_end": datetime.now(timezone.utc).isoformat(),
                        "duration_s": round(time.monotonic() - t0, 4),
                        "method": request.method,
                        "path": request.path_qs,
                        "upstream_url": upstream_url,
                        "stream": False,
                        "aborted": False,
                        "request_headers": _redact_headers(request.headers),
                        "request_body": req_json,
                        "clamped_max_output_tokens": clamped_max_output_tokens,
                        "status": response_status,
                        "response_headers": response_headers_logged,
                        "response_body": response_body_logged,
                        "usage": {
                            "input_tokens": usage_in,
                            "output_tokens": usage_out,
                            "total_tokens": usage_in + usage_out,
                            "estimated": usage_estimated,
                            "raw": usage_raw,
                        },
                        "budget_after": snap_after,
                        "error": None,
                    }
                )
                return web.Response(
                    status=up_resp.status,
                    body=resp_bytes,
                    headers=resp_headers,
                )
        except asyncio.TimeoutError:
            error_msg = "Upstream request timed out (run timeout or upstream stall)"
            status_out = 504
            if not usage_committed:
                snap_after = await self.budget.record_usage(0, 0, estimated=False)
                usage_committed = True
            else:
                snap_after = self.budget.snapshot()
            await self._write_log(
                {
                    "event": "responses",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "upstream_url": upstream_url,
                    "stream": req_stream,
                    "aborted": aborted,
                    "request_headers": _redact_headers(request.headers),
                    "request_body": req_json,
                    "clamped_max_output_tokens": clamped_max_output_tokens,
                    "status": status_out,
                    "budget_after": snap_after,
                    "error": error_msg,
                }
            )
            return web.json_response(
                {
                    "error": {
                        "message": error_msg,
                        "type": "timeout_error",
                        "code": "upstream_timeout",
                    }
                },
                status=status_out,
            )
        except Exception as exc:
            error_msg = f"Upstream /v1/responses error: {type(exc).__name__}: {exc}"
            status_out = 502
            if not usage_committed:
                snap_after = await self.budget.record_usage(0, 0, estimated=False)
                usage_committed = True
            else:
                snap_after = self.budget.snapshot()
            await self._write_log(
                {
                    "event": "responses",
                    "request_id": req_id,
                    "timestamp_start": ts_start,
                    "timestamp_end": datetime.now(timezone.utc).isoformat(),
                    "duration_s": round(time.monotonic() - t0, 4),
                    "method": request.method,
                    "path": request.path_qs,
                    "upstream_url": upstream_url,
                    "stream": req_stream,
                    "aborted": aborted,
                    "request_headers": _redact_headers(request.headers),
                    "request_body": req_json,
                    "clamped_max_output_tokens": clamped_max_output_tokens,
                    "status": status_out,
                    "budget_after": snap_after,
                    "error": error_msg,
                }
            )
            return web.json_response(
                {
                    "error": {
                        "message": error_msg,
                        "type": "server_error",
                        "code": "upstream_error",
                    }
                },
                status=status_out,
            )
        finally:
            if not usage_committed:
                await self.budget.record_usage(0, 0, estimated=False)

    async def _handle_unsupported(self, request: web.Request) -> web.Response:
        msg = (
            f"Unsupported endpoint {request.method} {request.path}. "
            "Supported endpoints: POST /v1/responses, GET /v1/models, GET /budget"
        )
        await self._write_log(
            {
                "event": "unsupported",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "method": request.method,
                "path": request.path_qs,
                "status": 404,
                "error": msg,
            }
        )
        return web.json_response(
            {
                "error": {
                    "message": msg,
                    "type": "invalid_request_error",
                    "code": "unsupported_endpoint",
                }
            },
            status=404,
        )
