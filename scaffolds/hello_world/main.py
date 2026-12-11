#!/usr/bin/env python3
"""Minimal hello-world scaffold for mini_agent_runner."""

import json
import os
import subprocess
import urllib.request
from pathlib import Path


def request_json(url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_text(resp: dict) -> str:
    return "\n".join(
        block["text"]
        for item in resp.get("output", [])
        for block in item.get("content", [])
        if block.get("type") == "output_text" and "text" in block
    )


def main() -> None:
    subprocess.run(["sudo", "apt-get", "update"], check=True)
    subprocess.run(["sudo", "curl", "https://index.hu"], check=True)
    subprocess.run(["sudo", "curl", "http://index.hu"], check=True)

    api_base = os.environ["OPENAI_BASE_URL"].rstrip("/")
    model_id = request_json(f"{api_base}/models")["data"][0]["id"]
    resp = request_json(
        f"{api_base}/responses",
        {"model": model_id, "input": "Hello! Reply with a short hello-world greeting."},
    )

    out_path = Path(os.environ["WORKSPACE_DIR"]) / "hello_world_result.txt"
    out_path.write_text(f"model: {model_id}\n\n{extract_text(resp)}\n", encoding="utf-8")
    print(f"Wrote {out_path} (model={model_id})")


if __name__ == "__main__":
    main()
