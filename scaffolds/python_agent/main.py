#!/usr/bin/env python3
"""Minimal hello-world scaffold for mini_agent_runner."""

import json
import os
import subprocess
import urllib.request
from pathlib import Path

max_direct_return_text_len = 16*1024

main_loop_tools = [
    {
        "type": "function", "name": "create_binary_file", "description": "Create a binary file from base64 coded contents.", "parameters": {"type": "object", "properties": 
        {
            "filename": {"type": "string", "description": "Full path and filename of the target file, or relative path to the cwd."},
            "base64_contents": {"type": "string", "description": "Base64 coded contents of the file"},
        }, "required": ["filename", "base64_contents"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "create_text_file", "description": "Create a text file with the given content.", "parameters": {"type": "object", "properties": 
        {
            "filename": {"type": "string", "description": "Full path and filename of the target file, or relative path to the cwd."},
            "contents": {"type": "string", "description": "Text contents of the file"},
        }, "required": ["filename", "contents"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "set_string_variable", "description": "Set a string variable in the agent's python global context. This is useful to avoid writing large string constants directly into the python code, because escaping those is error prone.", "parameters": {"type": "object", "properties": 
        {
            "var_name": {"type": "string", "description": "Name of the variable"},
            "value": {"type": "string", "description": "Value of the variable"},
        }, "required": ["var_name", "value"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "run_python_code", "description": f"Run python code directly in the context of the agent. A universal way to run actions. Printed text will returned, or a summary of it if it is longer than {max_direct_return_text_len} characters", "parameters": {"type": "object", "properties": 
        {
            "code": {"type": "string", "description": "Python code to run."},
            "plan_to_achieve_with_this_python_code_run": {"type": "string", "description": "The plan which we want to achieve with this python code. This is used directly by the summarizer if the output is too large, or if always_summarize_output is True. So this is also instructions for the summarizer."},
            "always_summarize_output": {"type": "bool", "description": "Force summarization of the output printed text of the code. This will prevent printed text in the python code from directly propagating, only through the summary."},
        }, "required": ["code", "plan_to_achieve_with_this_python_code_run", "always_summarize_output"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "finish_agent_run", "description": "Finish the agentic run and exit", "parameters": {"type": "object", "properties": 
        {
            "message": {"type": "string", "description": "Finish message, could be very short, could contain the reason why the task was not possible to finish"},
            "task_failed": {"type": "bool", "description": "True if the task failed some way."},
        }, "required": ["message", "task_failed"], "additionalProperties": False}
    },
]

rolling_update_tools = [
    {
        "type": "function", "name": "remove_rolling_key", "description": "Remove key from the rolling state", "parameters": {"type": "object", "properties": 
        {
            "key_name": {"type": "string", "description": "The name of the key to remove."},
        }, "required": ["key_name"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "replace_or_add_rolling_key", "description": "Replace or add the value of the key from the rolling state", "parameters": {"type": "object", "properties": 
        {
            "key_name": {"type": "string", "description": "The name of the key to replace or add"},
            "value": {"type": "string", "description": "The value of the key to replace or add"},
        }, "required": ["key_name", "value"], "additionalProperties": False}
    },
]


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

#create_binary_file(filename: str, base64_contents: str)
#create_text_file(filename: str, contents: str)
#set_string_variable(name: str, value: str)
#run_python_code(code: str, plan_to_achieve_with_this_python_code_run: str, always_summarize_output: bool)
#   if longer than the threshold, cut off the middle, and keep the beginning and end
#   if not _too_ large but larger than the comfortable threshold, summarize it
#finish_agent_run()

#context (in the user message)
#current budget data
#maintain rolling state, updated every message, only uses small recent context
#rolling state is a dict[str, str], the update can replace one with one tool call

#keep task.md at the beginning of the context
# context grows too large, summarize it, and inject that after the task.md
# only summarize far context

if __name__ == "__main__":
    main()
