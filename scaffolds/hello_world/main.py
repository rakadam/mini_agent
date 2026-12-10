#!/usr/bin/env python3
"""Minimal hello-world scaffold for mini_agent_runner.

1. Runs `apt-get update` through the configured egress proxy.
2. Queries `GET /v1/models` and selects the first listed model.
3. Sends a single hello-world request to `POST /v1/responses`.
4. Writes the response text to `hello_world_result.txt` in the workspace.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def resolve_workspace_dir() -> Path:
    env_ws = os.environ.get("WORKSPACE_DIR")
    if env_ws:
        return Path(env_ws)
    if Path("/workspace").is_dir():
        return Path("/workspace")
    return Path.cwd()


def resolve_api_base() -> str:
    openai_base = os.environ.get("OPENAI_BASE_URL")
    if openai_base:
        return openai_base.rstrip("/")
    llm_base = os.environ.get("LLM_API_BASE", "http://10.0.2.100:8000").rstrip("/")
    if llm_base.endswith("/v1"):
        return llm_base
    return f"{llm_base}/v1"


def http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    api_key: str | None = None,
    timeout: float = 60.0,
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    # Always connect directly to the local LLM proxy (bypassing HTTP_PROXY/HTTPS_PROXY).
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed with HTTP {exc.code}: {raw}") from exc


def extract_response_text(resp: dict[str, Any]) -> str:
    """Extract assistant text from a /v1/responses JSON payload."""
    top = resp.get("output_text")
    if isinstance(top, str) and top.strip():
        return top.strip()

    parts: list[str] = []
    output = resp.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            content = item.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    text = block.get("text")
                    if isinstance(text, str) and btype in (None, "output_text", "text"):
                        parts.append(text)
    joined = "\n".join(p.strip() for p in parts if p.strip()).strip()
    if joined:
        return joined
    return json.dumps(resp, indent=2, ensure_ascii=False)


def run_apt_update() -> subprocess.CompletedProcess[str]:
    """Run `apt-get update` using the configured HTTP/HTTPS egress proxy."""
    cmd = ["apt-get", "update"]
    http_proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    https_proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    if http_proxy:
        cmd.extend(["-o", f"Acquire::http::Proxy={http_proxy}"])
    if https_proxy:
        cmd.extend(["-o", f"Acquire::https::Proxy={https_proxy}"])
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        cmd = ["sudo", "DEBIAN_FRONTEND=noninteractive", *cmd]

    print(f"[hello_world] Running: {' '.join(cmd)}", flush=True)
    env = os.environ.copy()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    if proc.stdout:
        print(proc.stdout.strip(), flush=True)
    if proc.stderr:
        print(proc.stderr.strip(), file=sys.stderr, flush=True)
    return proc


def main() -> int:
    workspace_dir = resolve_workspace_dir()
    workspace_dir.mkdir(parents=True, exist_ok=True)
    api_base = resolve_api_base()
    api_key = os.environ.get("OPENAI_API_KEY", "local-proxy")

    # 1. Run apt update through the egress proxy
    apt_proc = run_apt_update()
    if apt_proc.returncode != 0:
        print(
            f"[hello_world] ERROR: apt-get update failed with rc={apt_proc.returncode}",
            file=sys.stderr,
            flush=True,
        )
        return apt_proc.returncode

    # 2. List models from /v1/models and pick the first one
    models_url = f"{api_base}/models"
    print(f"[hello_world] Querying {models_url}...", flush=True)
    _status, models_payload = http_json("GET", models_url, api_key=api_key)
    models = models_payload.get("data") if isinstance(models_payload, dict) else None
    if (
        not isinstance(models, list)
        or not models
        or not isinstance(models[0], dict)
        or not models[0].get("id")
    ):
        raise RuntimeError(f"No models returned by {models_url}: {models_payload!r}")
    model_id = str(models[0]["id"])
    print(f"[hello_world] Selected model: {model_id}", flush=True)

    # 3. Fire a single hello-world request to /v1/responses
    responses_url = f"{api_base}/responses"
    prompt = "Hello! Please reply with a short hello-world greeting."
    print(f"[hello_world] Sending request to {responses_url}...", flush=True)
    _status, resp_payload = http_json(
        "POST",
        responses_url,
        payload={"model": model_id, "input": prompt},
        api_key=api_key,
        timeout=120.0,
    )
    if not isinstance(resp_payload, dict):
        raise RuntimeError(f"Unexpected response payload: {resp_payload!r}")

    reply_text = extract_response_text(resp_payload)

    # 4. Save the response to a text file in the workspace
    output_path = workspace_dir / "hello_world_result.txt"
    result_text = (
        f"model: {model_id}\n"
        f"response_id: {resp_payload.get('id', '')}\n"
        f"apt_update_rc: {apt_proc.returncode}\n"
        f"\n"
        f"{reply_text}\n"
    )
    output_path.write_text(result_text, encoding="utf-8")
    print(f"[hello_world] Wrote result to {output_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
