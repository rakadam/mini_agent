# mini_agent_runner

Host-side QEMU VM runner with a built-in budget-enforcing LLM proxy and an address/port-logging HTTP/HTTPS egress proxy.

Bring your own experiment scaffold via `--scaffold-dir` (a minimal smoke-test example lives in `scaffolds/hello_world/main.py`).

## Architecture

```text
Guest VM (QEMU + KVM, -netdev user,restrict=on,ipv6=off)
  ├── /home/user/workspace   (per-run ext4 volume built rootlessly via mke2fs -d; zero live host mounts)
  ├── /home/user/app         (optional copy of --scaffold-dir on the same ext4 volume)
  ├── http://10.0.2.100:8000 ──guestfwd──▶ Host LLM Proxy ──▶ Local LLM (--upstream-url)
  │     ├── POST /v1/responses  (full request/response/SSE JSONL log, budget enforcement & clamping)
  │     ├── GET  /v1/models     (proxied & logged)
  │     └── GET  /budget        (also /v1/budget; returns limits, used, remaining)
  └── http://10.0.2.101:3128 ──guestfwd──▶ Host Egress Proxy ──▶ Public Internet only
        └── HTTP + HTTPS CONNECT (logs dest host/port/IP/status/bytes; blocks LAN/loopback/CGNAT/link-local)
```

Because QEMU runs with `restrict=on`, the VM has **no direct route** to the host, LAN, or raw internet—no `sudo`, no host `nftables`/`iptables`, and no bridge configuration are required.

## Host Prerequisites

- Python `>= 3.11`
- `qemu-system-x86_64`, `qemu-img` (`qemu-system-x86` and `qemu-utils` on Ubuntu/Debian)
- `mke2fs` and `debugfs` (`e2fsprogs` — usually preinstalled)
- Optional (recommended): `socat` for low-overhead `guestfwd` TCP relaying (automatically falls back to `python -m mini_agent_runner.tcp_bridge`)
- A cloud `qcow2` base image (e.g. Ubuntu 24.04 cloud image `noble-server-cloudimg-amd64.img`)

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
```

## Usage

### Run a VM episode

```bash
python3 run_vm.py \
  --base-image ~/vm-images/ubuntu-24.04-cloudimg-amd64.qcow2 \
  --upstream-url http://127.0.0.1:8018/v1 \
  --task-file ./tasks/example.txt \
  --copy-dir ./task_inputs/example \
  --scaffold-dir ./my_scaffold \
  --run-cmd "python3 /home/user/app/main.py" \
  --max-requests 50 \
  --max-input-tokens 500000 \
  --max-output-tokens 100000 \
  --timeout 600 \
  --extract-workspace ./out_workspace
```

### Proxies-only mode (for local testing without QEMU)

```bash
python3 run_vm.py \
  --proxies-only \
  --upstream-url http://127.0.0.1:8018/v1 \
  --llm-bind-port 8000 \
  --egress-bind-port 3128 \
  --max-requests 20 \
  --max-input-tokens 200000 \
  --max-output-tokens 50000 \
  --timeout 300
```

## Environment Inside the VM

Cloud-init configures neutral environment variables in `/etc/environment` and `/etc/profile.d/devbox_env.sh` (plus `/etc/apt/apt.conf.d/99proxy`):

- `OPENAI_BASE_URL=http://10.0.2.100:8000/v1` and `OPENAI_API_KEY=local-proxy`
- `LLM_API_BASE=http://10.0.2.100:8000`
- `LLM_BUDGET_URL=http://10.0.2.100:8000/budget`
- `HTTP_PROXY` / `HTTPS_PROXY` = `http://10.0.2.101:3128`
- `NO_PROXY=127.0.0.1,localhost,10.0.2.100,10.0.2.101`
- `WORKSPACE_DIR=/home/user/workspace`
- `TASK_FILE=/home/user/workspace/task.txt` (when `--task-file` is passed)
- `APP_DIR=/home/user/app` (when `--scaffold-dir` is passed)

## `GET /budget` Response Format

```json
{
  "limits": {
    "max_requests": 50,
    "max_input_tokens": 500000,
    "max_output_tokens": 100000,
    "timeout_seconds": 600.0
  },
  "used": {
    "requests": 3,
    "in_flight_requests": 0,
    "input_tokens": 14200,
    "output_tokens": 1850,
    "total_tokens": 16050,
    "estimated_usage_requests": 0,
    "elapsed_seconds": 12.41
  },
  "remaining": {
    "requests": 47,
    "input_tokens": 485800,
    "output_tokens": 98150,
    "timeout_seconds": 587.59
  },
  "exhausted": false,
  "exhausted_reasons": [],
  "started_at": "2026-12-10T21:30:00+00:00"
}
```

## Per-Run Output Directory

Each run writes its artifacts to `--run-dir` (default `runs/run_<UTC>_<id>`):

- `llm.jsonl` — complete log of every `/v1/responses`, `/v1/models`, and `/budget` call (including full JSON bodies, SSE streams, token usage, clamping, and aborts)
- `egress.jsonl` — destination host, port, resolved IP, allow/block decision, status code, timing, and byte counts
- `serial.log` — guest serial console output
- `workspace.ext4` — final guest workspace disk image
- `root-overlay.qcow2` — copy-on-write root filesystem diff against `--base-image`
- `seed.iso` — generated cloud-init NoCloud ISO
- `run_meta.json` — run configuration, exit codes, and final budget snapshot

## Running Tests

```bash
pytest
```
