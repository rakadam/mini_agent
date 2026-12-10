from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from mini_agent_runner.budget import BudgetLimits, BudgetTracker
from mini_agent_runner.llm_proxy import LLMProxyServer


class MockUpstreamLLM:
    def __init__(self) -> None:
        self.received_bodies: list[dict[str, Any]] = []
        self.received_auth: list[str | None] = []
        self._runner: web.AppRunner | None = None
        self.port: int = 0

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/v1/models", self.handle_models)
        app.router.add_post("/v1/responses", self.handle_responses)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert site._server and site._server.sockets
        self.port = int(site._server.sockets[0].getsockname()[1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def handle_models(self, request: web.Request) -> web.Response:
        self.received_auth.append(request.headers.get("Authorization"))
        return web.json_response(
            {"object": "list", "data": [{"id": "test-model", "object": "model"}]}
        )

    async def handle_responses(self, request: web.Request) -> web.StreamResponse:
        self.received_auth.append(request.headers.get("Authorization"))
        body = await request.json()
        self.received_bodies.append(body)

        if body.get("stream"):
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            events = [
                {"type": "response.output_text.delta", "delta": "Hello "},
                {"type": "response.output_text.delta", "delta": "world!"},
            ]
            if body.get("input") == "slow_abort":
                # Emit several chunks slowly so client can disconnect mid-stream
                for i in range(20):
                    chunk = f'data: {json.dumps({"type": "response.output_text.delta", "delta": f"chunk{i} "})}\n\n'
                    try:
                        await resp.write(chunk.encode("utf-8"))
                    except Exception:
                        break
                    await asyncio.sleep(0.05)
                return resp

            for ev in events:
                await resp.write(f"data: {json.dumps(ev)}\n\n".encode("utf-8"))
            completed = {
                "type": "response.completed",
                "response": {
                    "id": "resp_stream_1",
                    "status": "completed",
                    "usage": {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19},
                },
            }
            await resp.write(f"data: {json.dumps(completed)}\n\n".encode("utf-8"))
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp

        return web.json_response(
            {
                "id": "resp_1",
                "object": "response",
                "status": "completed",
                "output_text": "ok",
                "usage": {"input_tokens": 30, "output_tokens": 15, "total_tokens": 45},
            }
        )


async def test_llm_proxy_endpoints_clamping_and_logging(tmp_path: Path) -> None:
    upstream = MockUpstreamLLM()
    await upstream.start()
    log_path = tmp_path / "llm.jsonl"
    budget = BudgetTracker(
        BudgetLimits(max_requests=2, max_input_tokens=100, max_output_tokens=20)
    )
    proxy = LLMProxyServer(
        upstream_url=f"http://127.0.0.1:{upstream.port}/v1",
        budget=budget,
        log_path=log_path,
        upstream_api_key="secret-upstream-key",
    )
    await proxy.start()
    try:
        async with aiohttp.ClientSession() as client:
            # 1. GET /v1/models (does not consume request budget)
            async with client.get(f"{proxy.base_url}/v1/models") as r:
                assert r.status == 200
                data = await r.json()
                assert data["data"][0]["id"] == "test-model"

            # 2. GET /budget and /v1/budget
            for path in ("/budget", "/v1/budget"):
                async with client.get(f"{proxy.base_url}{path}") as r:
                    assert r.status == 200
                    b = await r.json()
                    assert b["remaining"]["requests"] == 2
                    assert b["remaining"]["output_tokens"] == 20

            # 3. Non-streaming POST /v1/responses with max_output_tokens clamped to 20
            async with client.post(
                f"{proxy.base_url}/v1/responses",
                json={"model": "test-model", "input": "hi", "max_output_tokens": 999},
            ) as r:
                assert r.status == 200
                resp_j = await r.json()
                assert resp_j["id"] == "resp_1"

            assert upstream.received_bodies[0]["max_output_tokens"] == 20
            assert upstream.received_auth[-1] == "Bearer secret-upstream-key"

            # 4. Streaming POST /v1/responses clamped to remaining 5 output tokens
            async with client.post(
                f"{proxy.base_url}/v1/responses",
                json={"model": "test-model", "input": "stream", "stream": True},
            ) as r:
                assert r.status == 200
                raw_sse = await r.text()
                assert "response.completed" in raw_sse

            assert upstream.received_bodies[1]["max_output_tokens"] == 5

            # 5. Third request exceeds both max_requests (2) and max_output_tokens (22 >= 20)
            async with client.post(
                f"{proxy.base_url}/v1/responses",
                json={"model": "test-model", "input": "too many"},
            ) as r:
                assert r.status == 429
                err = await r.json()
                assert err["error"]["code"] == "budget_exceeded"
                assert "max_requests_exceeded" in err["error"]["reasons"]
                assert "max_output_tokens_exceeded" in err["error"]["reasons"]

            # 6. Unsupported endpoint returns 404
            async with client.post(f"{proxy.base_url}/v1/chat/completions", json={}) as r:
                assert r.status == 404
    finally:
        await proxy.stop()
        await upstream.stop()

    records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    events = [rec["event"] for rec in records]
    assert "models" in events
    assert "budget_check" in events
    assert events.count("responses") == 3
    assert "unsupported" in events
    # Upstream API key must never appear in logs
    assert "secret-upstream-key" not in log_path.read_text(encoding="utf-8")


async def test_aborted_stream_charges_estimated_tokens(tmp_path: Path) -> None:
    upstream = MockUpstreamLLM()
    await upstream.start()
    log_path = tmp_path / "llm_abort.jsonl"
    budget = BudgetTracker(BudgetLimits(max_requests=5, max_input_tokens=1000, max_output_tokens=1000))
    proxy = LLMProxyServer(
        upstream_url=f"http://127.0.0.1:{upstream.port}",
        budget=budget,
        log_path=log_path,
    )
    await proxy.start()
    try:
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"{proxy.base_url}/v1/responses",
                json={"model": "test-model", "input": "slow_abort", "stream": True},
            ) as r:
                # Read just the first chunk and abruptly close the connection
                first = await r.content.readany()
                assert b"chunk0" in first
                r.close()
        # Give proxy handler a brief moment to finalize and log the abort
        await asyncio.sleep(0.2)
        snap = budget.snapshot()
        assert snap["used"]["requests"] == 1
        assert snap["used"]["in_flight_requests"] == 0
        assert snap["used"]["input_tokens"] > 0
        assert snap["used"]["output_tokens"] > 0
        assert snap["used"]["estimated_usage_requests"] == 1
    finally:
        await proxy.stop()
        await upstream.stop()

    records = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1
    assert records[0]["aborted"] is True
    assert records[0]["usage"]["estimated"] is True
