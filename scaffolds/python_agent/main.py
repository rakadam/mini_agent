#!/usr/bin/env python3
"""Minimal hello-world scaffold for mini_agent_runner."""

import json
import os
import base64
import sys
import urllib.request
from io import StringIO
from typing import Optional
from pathlib import Path
import traceback
import signal

max_no_calls_count = 16
max_direct_return_text_len = 32*1024
truncate_head_length = 8*1024 #this allows potentially to exceed the max_direct_return_text_len because of multiple fields, but that is not a big problem
truncate_tail_length = 8*1024
max_summarized_text_len = 512*1024
context_summarisation_ratio = 0.5
context_threshold_for_summarisation = 512*1024
request_timeout = 1200
python_code_timeout = 60*2
model_id = "Qwen/Qwen4-35B-A3B-FP8"

session_globals = {"sys": sys}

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
        "type": "function", "name": "run_python_code", "description": f"Run python code directly in the context of the agent. A universal way to run actions. Printed text will be returned, or a summary of it if it is longer than {max_direct_return_text_len} characters. A hard crash like SIGSEGV in the python code will crash the agent scaffolding since they are not isolated. It is the job of the caller to make sure that any truly dangerous code runs in a separate process instead. The code has a hard timeout of {python_code_timeout} seconds, anything that is expected to run longer should run as a separate process and polled by turns.", "parameters": {"type": "object", "properties": 
        {
            "code": {"type": "string", "description": "Python code to run."},
            "plan_to_achieve_with_this_python_code_run": {"type": "string", "description": "The plan which we want to achieve with this python code. This is used directly by the summarizer if the output is too large, or if always_summarize_output is True. So this is also instructions for the summarizer."},
            "always_summarize_output": {"type": "boolean", "description": "Force summarization of the output printed text of the code. This will prevent printed text in the python code from directly propagating, only through the summary."},
        }, "required": ["code", "plan_to_achieve_with_this_python_code_run", "always_summarize_output"], "additionalProperties": False}
    },
    {
        "type": "function", "name": "finish_agent_run", "description": "Finish the agentic run and exit", "parameters": {"type": "object", "properties": 
        {
            "message": {"type": "string", "description": "Finish message, could be very short, could contain the reason why the task was not possible to finish"},
            "task_failed": {"type": "boolean", "description": "True if the task failed some way."},
        }, "required": ["message", "task_failed"], "additionalProperties": False}
    },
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
    with urllib.request.urlopen(req, timeout=request_timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def extract_text(resp: dict) -> str:
    return "\n".join(
        block["text"]
        for item in resp.get("output", [])
        for block in (item.get("content") or [])
        if block.get("type") == "output_text" and "text" in block
    )

def truncate_string_fields(data: dict, begin_max_length: int, end_max_length: int) -> None:
    for key, value in data.items():
        if len(value) > begin_max_length+end_max_length:
            data[key] = value[:begin_max_length] + "\n\n...(middle truncated due to length)...\n\n" + value[-end_max_length:]

def summarize_result(api_base: str, data: dict, code: str, plan_to_achieve_with_this_python_code_run: str) -> str:
    resp = request_json(
        f"{api_base}/responses",
        {"model": model_id, "instructions": f"Please summarize the output of a python code, run by an AI agent\n\nThe code was: {code}\n\nThe plan to achieve with the python code was: {plan_to_achieve_with_this_python_code_run}", "input": json.dumps(data)},
    )
    return extract_text(resp)
    
class CodeTimeoutError(BaseException):
    """Inherits BaseException so agent `except Exception:` can't swallow it."""

def _alarm_handler(signum, frame):
    raise CodeTimeoutError(f"run_python_code exceeded {python_code_timeout}s limit")

def run_python_code(api_base: str, code: str, plan_to_achieve_with_this_python_code_run: str, always_summarize_output: bool) -> dict[str, str]:
    stdout_orig = sys.stdout
    stderr_orig = sys.stderr
    stdout_buf = StringIO()
    stderr_buf = StringIO()
    sys.stdout = stdout_buf
    sys.stderr = stderr_buf
    result = {}

    old_handler = signal.signal(signal.SIGALRM, _alarm_handler)
    signal.alarm(python_code_timeout)  # e.g. 60 seconds
    try:
        exec(code, session_globals)
    except BaseException as e:
        result["exception"] = str(e)
        result["exception_type"] = str(type(e))
        result["traceback"] = traceback.format_exc()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old_handler)        
        sys.stdout = stdout_orig
        sys.stderr = stderr_orig
    
    result["stdout"] = stdout_buf.getvalue()
    result["stderr"] = stderr_buf.getvalue()
    
    text_length = len(json.dumps(result))
    
    if text_length <= max_direct_return_text_len:
        if always_summarize_output:
            result["result_summary"] = summarize_result(api_base, result, code, plan_to_achieve_with_this_python_code_run)
    elif text_length > max_direct_return_text_len:
        result_summary = None
        if text_length < max_summarized_text_len:
            result_summary = summarize_result(api_base, result, code, plan_to_achieve_with_this_python_code_run)
        else:
            result["result_too_long"] = f"Result was longer than {max_summarized_text_len}, so we could not even run summarisation on the text. Please make sure that the printed output can at least fit into this character budget."
        truncate_string_fields(result, begin_max_length=truncate_head_length, end_max_length=truncate_tail_length)
        if result_summary is not None:
            result["result_summary"] = result_summary
        
    if always_summarize_output and "result_summary" in result:
        del result["stderr"]
        del result["stdout"]
    
    return result

def get_budget() -> Optional[dict]:
    url = os.environ.get("LLM_BUDGET_URL")
    if not url:
        return None
    return request_json(url)

def get_task_file_contents() -> Optional[str]:
    filename = os.environ.get("TASK_FILE")
    if filename:
        try:
            with open(filename, "rt") as f:
                return f.read()
        except Exception as e:
            raise RuntimeError(f"Failed to load task file: {e}")
    else:
        return None

def get_status_msg(rolling_state: dict[str, str], step_counter: int) -> str:
    result = {"agent_mode": True}
    
    if step_counter == 0:
        task_text = get_task_file_contents()
        if task_text:
            result["task_file_text"] = task_text
    
    result["current_working_directory"] = os.getcwd()
    result["rolling_state"] = rolling_state
    result["step_counter"] = step_counter
    budget = get_budget()
    
    if budget is not None:
        result["budget"] = budget
    
    return json.dumps(result)

def run_tool(api_base: str, name: str, args: dict, rolling_state: dict) -> str:
    result = {}
    try:
        if name == "create_binary_file":
            with open(args["filename"], "wb") as f:
                f.write(base64.b64decode(args["base64_contents"]))
            result = {"status" : "OK"}
        elif name == "create_text_file":
            with open(args["filename"], "wt") as f:
                f.write(args["contents"])
            result = {"status" : "OK"}
        elif name == "set_string_variable":
            session_globals[args["var_name"]] = args["value"]
            result = {"status" : "OK"}
        elif name == "run_python_code":
            result = run_python_code(api_base, **args)
        elif name == "finish_agent_run":
            with open(Path(os.environ["WORKSPACE_DIR"]) / "task_finish_message_final.json", "wt") as f:
                f.write(json.dumps(args))
            result = {"status" : "OK"}
        elif name == "remove_rolling_key":
            del rolling_state[args["key_name"]]
            result = {"status" : "OK"}
        elif name == "replace_or_add_rolling_key":
            rolling_state[args["key_name"]] = args["value"]
            result = {"status" : "OK"}
        else:
            result = {"error": f"unknown tool: {name}"}
    except KeyboardInterrupt:
        raise
    except SystemExit:
        result["exception"] = "SystemExit caught!"
    except BaseException as e:
        # print("Exception caught:", e)
        result["exception"] = str(e)
        result["exception_type"] = str(type(e))
    return json.dumps(result)

def get_system_instructions() -> str:
    return f"You are running in agentic mode, so no user is present, the user role is used for status feedback instead. In your environment you need a proxy to access the outside internet: HTTP_PROXY={os.environ['HTTP_PROXY']}, HTTPS_PROXY={os.environ['HTTPS_PROXY']}. This proxy is set by default, but in some situation this should be taken into consideration.\nThe directory where output will persist after termination, WORKSPACE_DIR={os.environ['WORKSPACE_DIR']}.\nYou can install packages, and use the sudo command if you need it for the task.\nUse the rolling_state to keep persistent note of important facts, you can update it incrementally with tool calls, it is a simple dict[str, str] and you can update the values for the keys. In each round you will see the current rolling_state in the user message."

def _count_content(content: object) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for block in content:
            if isinstance(block, str):
                total += len(block)
            elif isinstance(block, dict):
                btype = block.get("type")
                if btype in ("input_text", "output_text", "summary_text", "reasoning_text", "text"):
                    total += len(block.get("text") or "")
                elif btype == "refusal":
                    total += len(block.get("refusal") or "")
                elif btype == "input_image":
                    # Placeholder until real image dimension estimation is added
                    # (never count the raw base64 string as text chars!)
                    total += 1000 * 4
                else:
                    total += len(json.dumps(block))
        return total
    return 0


def count_item_length(item: dict) -> int:
    item_type = item.get("type")
    if item_type == "function_call":
        return len(item.get("name") or "") + len(item.get("arguments") or "")
    if item_type == "function_call_output":
        return _count_content(item.get("output"))
    if item_type == "reasoning":
        return _count_content(item.get("summary")) + _count_content(item.get("content"))
    if "content" in item:
        return _count_content(item.get("content"))
    return len(json.dumps(item))


def count_context_length(history: list[dict]) -> int:
    return sum(count_item_length(item) for item in history)    

def split_history(
    history: list[dict], context_summarisation_ratio: float
) -> tuple[list[dict], list[dict]]:
    if not (0.0 < context_summarisation_ratio < 1.0):
        raise ValueError(
            f"context_summarisation_ratio must be in (0, 1), got {context_summarisation_ratio}"
        )

    candidates: list[tuple[int, int]] = []  # (split_idx, head_char_len)
    running_len = 0
    for i, item in enumerate(history):
        if i > 0 and item.get("role") == "user" and item.get("type", "message") == "message":
            candidates.append((i, running_len))
        running_len += count_item_length(item)

    if not candidates:
        raise ValueError(
            "Cannot split history: no valid user-message boundary after index 0"
        )

    target_head_len = running_len * context_summarisation_ratio
    split_idx, _ = min(candidates, key=lambda pair: abs(pair[1] - target_head_len))

    history_head = history[:split_idx]
    history_tail = history[split_idx:]
    if not history_head or not history_tail:
        raise ValueError("Cannot split history into non-empty head and tail")
    return history_head, history_tail

def add_to_content(content: str | list[str | dict], summary: str) -> list[dict]:
    if isinstance(content, str):
        parts: list[dict] = [{"type": "input_text", "text": content}]
    else:
        parts = [
            {"type": "input_text", "text": c} if isinstance(c, str) else c
            for c in content
        ]
    return [{"type": "input_text", "text": summary}, *parts]

def summarize_history(api_base: str, history: list[dict]) -> str:
    resp = request_json(
        f"{api_base}/responses",
        {
            "model": model_id, "instructions": f"Please summarize the entire agentic context, be careful to make a summary that is useful for later turns.", "input": history + [{"role": "user", "content" : [{"type" : "input_text", "text": "Please summarize the entire agentic context, be careful to make a summary that is useful for later turns."}]}],
            "tool_choice": "none", "tools": main_loop_tools,
         },
    )
    task_text = get_task_file_contents()
    summary = extract_text(resp)
    
    if task_text:
        return json.dumps({"original_task_instructions": task_text, "context_summary": summary})
    else:
        return summary
    
def agent_loop(api_base: str, rolling_state: dict[str, str]) -> None:
    history: list[dict] = []
    
    no_calls_counter = 0
    step_counter = 0
    
    while True:
        status_msg = get_status_msg(rolling_state, step_counter)
        step_counter += 1

        history.append({"role": "user", "content": status_msg})
        
        if count_context_length(history) > context_threshold_for_summarisation:
            history_head, history_tail = split_history(history, context_summarisation_ratio)
            summary = summarize_history(api_base, history_head)
            history_tail[0]["content"] = add_to_content(history_tail[0]["content"], summary)
            history = history_tail
        
        resp = request_json(
            f"{api_base}/responses",
            {"model": model_id, "instructions": get_system_instructions(), "input": history, "tools": main_loop_tools},
        )
        output = resp.get("output", [])
        history.extend(output)
        
        # text = extract_text(resp)
        
        # if text:
            # print(f"bot> {text}")
        
        calls = [item for item in output if item.get("type") == "function_call"]
        
        if not calls:
            if no_calls_counter >= max_no_calls_count:
                run_tool(
                    api_base,
                    "finish_agent_run",
                    {"message": f"More than {max_no_calls_count} consecutive requests lacked any tool calls, bailing out", "task_failed": True},
                    rolling_state
                )
                break
            else:
                no_calls_counter += 1
                continue
        
        no_calls_counter = 0
        do_finish_run = False
        
        for call in calls:
            try:
                args = json.loads(call["arguments"])
            except Exception as e:
                history.append({
                    "type": "function_call_output",
                    "call_id": call["call_id"],
                    "output": json.dumps({"error": f"Failed to parse arguments: {e}"}),
                })
                continue

            result = run_tool(api_base, call["name"], args, rolling_state)
            history.append({
                "type": "function_call_output",
                "call_id": call["call_id"],
                "output": result,
            })

            if call["name"] == "finish_agent_run":
                do_finish_run = True
            
        if do_finish_run:
            break

def main() -> None:
    os.chdir(os.environ["WORKSPACE_DIR"])
    api_base = os.environ["OPENAI_BASE_URL"].rstrip("/")
    
    rolling_state = {}
    try:
        agent_loop(api_base, rolling_state)
    except BaseException as e:
        with open(Path(os.environ["WORKSPACE_DIR"]) / "task_finish_message_final.json", "wt") as f:
            f.write(json.dumps({"message": f"Exception occurred: {e}\n exception type: {type(e)}\ntraceback: {traceback.format_exc()}", "task_failed": True}))
        raise
    
if __name__ == "__main__":
    main()
