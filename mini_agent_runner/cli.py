"""Single-entry CLI orchestrating the LLM proxy, egress proxy, and QEMU VM."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import signal
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .budget import BudgetLimits, BudgetTracker
from .egress_proxy import EgressProxyServer
from .llm_proxy import LLMProxyServer
from .vm import (
    GUEST_EGRESS_IP,
    GUEST_EGRESS_PORT,
    GUEST_LLM_IP,
    GUEST_LLM_PORT,
    RUNNER_EXIT_MARKER,
    DEFAULT_ROOT_SIZE,
    VMConfig,
    build_cloud_init_config,
    build_nocloud_iso,
    build_qemu_command,
    build_workspace_ext4,
    create_qcow2_overlay,
    extract_workspace_ext4,
    find_host_tool,
    kvm_available,
)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_vm.py",
        description=(
            "Launch an isolated QEMU VM (restrict=on) with built-in budget-enforcing "
            "LLM proxy (/v1/responses, /v1/models, /budget) and address/port-logging "
            "HTTP/HTTPS egress proxy."
        ),
    )

    # Mode & upstream
    p.add_argument(
        "--upstream-url",
        required=True,
        help="Upstream LLM server URL (e.g. http://127.0.0.1:8018/v1)",
    )
    p.add_argument(
        "--upstream-api-key",
        default=None,
        help="Optional Bearer API key sent upstream (defaults to UPSTREAM_API_KEY env var)",
    )
    p.add_argument(
        "--proxies-only",
        action="store_true",
        help="Run only the LLM and egress proxies locally without launching QEMU",
    )
    p.add_argument(
        "--llm-bind-port",
        type=int,
        default=0,
        help="Host bind port for LLM proxy (default: 0 = ephemeral, or e.g. 8000 with --proxies-only)",
    )
    p.add_argument(
        "--egress-bind-port",
        type=int,
        default=0,
        help="Host bind port for egress proxy (default: 0 = ephemeral, or e.g. 3128 with --proxies-only)",
    )

    # Budgets
    p.add_argument("--max-requests", type=int, default=None, help="Max /v1/responses requests")
    p.add_argument(
        "--max-input-tokens",
        type=int,
        default=None,
        help="Max cumulative input tokens across the run",
    )
    p.add_argument(
        "--max-output-tokens",
        type=int,
        default=None,
        help="Max cumulative output tokens across the run (also clamps per-request max_output_tokens)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="Wall-clock timeout in seconds for both the LLM budget and the VM run",
    )

    # Inputs & artifacts
    p.add_argument(
        "--base-image",
        type=Path,
        default=None,
        help="Base cloud qcow2 image (required unless --proxies-only)",
    )
    p.add_argument(
        "--task-file",
        type=Path,
        default=None,
        help="Task description .md file copied into /home/<user>/workspace/task.md",
    )
    p.add_argument(
        "--task-filename",
        default="task.md",
        help="Destination filename for --task-file inside workspace (default: task.md)",
    )
    p.add_argument(
        "--copy-dir",
        type=Path,
        default=None,
        help="Host directory whose contents are copied (NOT mounted) into /home/<user>/workspace",
    )
    p.add_argument(
        "--scaffold-dir",
        type=Path,
        default=None,
        help="Host directory containing your agent scaffold, copied into /home/<user>/app",
    )
    p.add_argument(
        "--run-cmd",
        default=None,
        help="Command executed inside the VM as guest user after boot (powers off VM on exit unless --keep-alive)",
    )
    p.add_argument(
        "--run-dir",
        type=Path,
        default=None,
        help="Directory for per-run logs, overlay, and workspace image (default: runs/run_<utc>_<id>)",
    )
    p.add_argument(
        "--extract-workspace",
        type=Path,
        default=None,
        help="Optional host directory to extract /workspace from workspace.ext4 via debugfs after VM exit",
    )

    # VM hardware & debug knobs
    p.add_argument("--memory", type=int, default=4096, help="VM RAM in MiB (default: 4096)")
    p.add_argument("--cpus", type=int, default=2, help="VM vCPUs (default: 2)")
    p.add_argument(
        "--workspace-size-mb",
        type=int,
        default=2048,
        help="Minimum size of workspace.ext4 in MiB (default: 2048)",
    )
    p.add_argument(
        "--root-size",
        default=DEFAULT_ROOT_SIZE,
        help=f"Virtual size of the per-run root overlay passed to qemu-img (default: {DEFAULT_ROOT_SIZE}; pass 'none' to keep base image size)",
    )
    p.add_argument("--hostname", default="devbox", help="Guest hostname (default: devbox)")
    p.add_argument("--guest-user", default="user", help="Guest username (default: user)")
    p.add_argument("--ssh-pubkey", type=Path, default=None, help="Optional SSH public key file")
    p.add_argument(
        "--ssh-port",
        type=int,
        default=None,
        help="Optional host loopback port forwarded to guest :22 for debugging (disabled by default)",
    )
    p.add_argument("--qemu-bin", default="qemu-system-x86_64", help="QEMU binary name or path")
    p.add_argument(
        "--bridge",
        choices=("auto", "socat", "python"),
        default="auto",
        help="TCP bridge used by QEMU guestfwd -cmd: (default: auto)",
    )
    p.add_argument("--no-kvm", action="store_true", help="Disable KVM even if /dev/kvm exists")
    p.add_argument(
        "--keep-alive",
        action="store_true",
        help="Do not automatically poweroff the VM after --run-cmd finishes",
    )
    p.add_argument(
        "--console-stdout",
        action="store_true",
        help="Mirror guest serial console output to host stdout in real time",
    )
    p.add_argument(
        "--interactive",
        action="store_true",
        help="Attach QEMU -nographic directly to your terminal (disables serial.log capture)",
    )
    return p


def _default_run_dir() -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short = uuid.uuid4().hex[:6]
    return Path("runs") / f"run_{ts}_{short}"


async def _run_proxies_only(
    args: argparse.Namespace,
    run_dir: Path,
    budget: BudgetTracker,
    llm_proxy: LLMProxyServer,
    egress_proxy: EgressProxyServer,
) -> int:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    print(f"[mini_agent_runner] run_dir      : {run_dir}", flush=True)
    print(f"[mini_agent_runner] LLM proxy    : {llm_proxy.base_url} (POST /v1/responses, GET /v1/models, GET /budget)", flush=True)
    print(f"[mini_agent_runner] Egress proxy : {egress_proxy.proxy_url}", flush=True)
    print("[mini_agent_runner] Running in --proxies-only mode. Press Ctrl+C to stop.", flush=True)

    if args.timeout is not None:
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=args.timeout)
        except asyncio.TimeoutError:
            print("[mini_agent_runner] Timeout reached; shutting down proxies.", flush=True)
    else:
        await stop_event.wait()
    return 0


async def _stream_serial_output(
    stream: asyncio.StreamReader,
    serial_log: Path,
    mirror_stdout: bool,
) -> Optional[int]:
    exit_code: Optional[int] = None
    marker_re = re.compile(re.escape(RUNNER_EXIT_MARKER) + r"(-?\d+)")
    with serial_log.open("wb") as fp:
        while True:
            line = await stream.readline()
            if not line:
                break
            fp.write(line)
            fp.flush()
            text = line.decode("utf-8", errors="replace")
            if mirror_stdout:
                sys.stdout.write(text)
                sys.stdout.flush()
            match = marker_re.search(text)
            if match:
                try:
                    exit_code = int(match.group(1))
                except ValueError:
                    pass
    return exit_code


async def _run_async(args: argparse.Namespace) -> int:
    run_dir = (args.run_dir or _default_run_dir()).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    upstream_api_key = args.upstream_api_key or os.environ.get("UPSTREAM_API_KEY")
    limits = BudgetLimits(
        max_requests=args.max_requests,
        max_input_tokens=args.max_input_tokens,
        max_output_tokens=args.max_output_tokens,
        timeout_seconds=args.timeout,
    )
    budget = BudgetTracker(limits=limits)

    llm_log = run_dir / "llm.jsonl"
    egress_log = run_dir / "egress.jsonl"
    meta_path = run_dir / "run_meta.json"

    llm_proxy = LLMProxyServer(
        upstream_url=args.upstream_url,
        budget=budget,
        log_path=llm_log,
        bind_host="127.0.0.1",
        bind_port=args.llm_bind_port,
        upstream_api_key=upstream_api_key,
    )
    egress_proxy = EgressProxyServer(
        log_path=egress_log,
        bind_host="127.0.0.1",
        bind_port=args.egress_bind_port,
    )

    started_at = datetime.now(timezone.utc).isoformat()
    vm_exit_code: Optional[int] = None
    guest_cmd_exit_code: Optional[int] = None
    timed_out = False
    workspace_info: Optional[dict[str, Any]] = None
    qemu_cmd: Optional[list[str]] = None

    await llm_proxy.start()
    await egress_proxy.start()
    try:
        if args.proxies_only:
            rc = await _run_proxies_only(args, run_dir, budget, llm_proxy, egress_proxy)
            return rc

        if args.base_image is None:
            raise ValueError("--base-image is required unless --proxies-only is set")
        if not find_host_tool(args.qemu_bin):
            raise RuntimeError(f"QEMU binary not found: {args.qemu_bin}")

        ssh_pubkey_text: Optional[str] = None
        if args.ssh_pubkey is not None:
            ssh_pubkey_text = args.ssh_pubkey.read_text(encoding="utf-8").strip()

        vm_cfg = VMConfig(
            base_image=args.base_image.resolve(),
            run_dir=run_dir,
            llm_proxy_port=llm_proxy.port,
            egress_proxy_port=egress_proxy.port,
            memory_mb=args.memory,
            cpus=args.cpus,
            workspace_size_mb=args.workspace_size_mb,
            root_size=(
                None
                if not (args.root_size or "").strip() or args.root_size.strip().lower() == "none"
                else args.root_size.strip()
            ),
            hostname=args.hostname,
            guest_user=args.guest_user,
            task_file=args.task_file,
            task_filename=args.task_filename,
            copy_dir=args.copy_dir,
            scaffold_dir=args.scaffold_dir,
            run_cmd=args.run_cmd,
            keep_alive=args.keep_alive,
            ssh_pubkey=args.ssh_pubkey,
            ssh_port=args.ssh_port,
            qemu_bin=args.qemu_bin,
            bridge_mode=args.bridge,
            use_kvm=False if args.no_kvm else None,
            interactive=args.interactive,
        )

        root_overlay = create_qcow2_overlay(
            vm_cfg.base_image,
            run_dir / "root-overlay.qcow2",
            root_size=vm_cfg.root_size,
        )
        workspace_ext4 = run_dir / "workspace.ext4"
        workspace_info = build_workspace_ext4(
            workspace_ext4,
            size_mb=vm_cfg.workspace_size_mb,
            copy_dir=vm_cfg.copy_dir,
            task_file=vm_cfg.task_file,
            task_filename=vm_cfg.task_filename,
            scaffold_dir=vm_cfg.scaffold_dir,
        )

        instance_id = f"iid-{uuid.uuid4().hex[:12]}"
        meta_data, user_data, network_config = build_cloud_init_config(
            instance_id=instance_id,
            hostname=vm_cfg.hostname,
            guest_user=vm_cfg.guest_user,
            has_task_file=vm_cfg.task_file is not None,
            task_filename=vm_cfg.task_filename,
            has_scaffold_dir=vm_cfg.scaffold_dir is not None,
            run_cmd=vm_cfg.run_cmd,
            keep_alive=vm_cfg.keep_alive,
            ssh_pubkey_text=ssh_pubkey_text,
        )
        seed_iso = build_nocloud_iso(
            run_dir / "seed.iso",
            meta_data,
            user_data,
            network_config,
        )

        if not args.no_kvm and not kvm_available():
            print(
                "[mini_agent_runner] WARNING: /dev/kvm not accessible; falling back to software TCG emulation.",
                file=sys.stderr,
                flush=True,
            )

        qemu_cmd = build_qemu_command(
            vm_cfg,
            root_overlay=root_overlay,
            workspace_ext4=workspace_ext4,
            seed_iso=seed_iso,
        )

        # Ensure repo root is on PYTHONPATH so python -m mini_agent_runner.tcp_bridge works without pip install
        env = os.environ.copy()
        pkg_parent = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        if pkg_parent not in existing_pp.split(os.pathsep):
            env["PYTHONPATH"] = (
                f"{pkg_parent}{os.pathsep}{existing_pp}" if existing_pp else pkg_parent
            )

        print(f"[mini_agent_runner] run_dir      : {run_dir}", flush=True)
        print(
            f"[mini_agent_runner] LLM proxy    : {llm_proxy.base_url} -> guest http://{GUEST_LLM_IP}:{GUEST_LLM_PORT}",
            flush=True,
        )
        print(
            f"[mini_agent_runner] Egress proxy : {egress_proxy.proxy_url} -> guest http://{GUEST_EGRESS_IP}:{GUEST_EGRESS_PORT}",
            flush=True,
        )
        print(f"[mini_agent_runner] Launching VM : {qemu_cmd[0]}", flush=True)

        serial_log = run_dir / "serial.log"
        if args.interactive:
            proc = await asyncio.create_subprocess_exec(*qemu_cmd, env=env)
            try:
                if args.timeout is not None:
                    vm_exit_code = await asyncio.wait_for(proc.wait(), timeout=args.timeout)
                else:
                    vm_exit_code = await proc.wait()
            except asyncio.TimeoutError:
                timed_out = True
                proc.terminate()
                try:
                    vm_exit_code = await asyncio.wait_for(proc.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    vm_exit_code = await proc.wait()
        else:
            proc = await asyncio.create_subprocess_exec(
                *qemu_cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            assert proc.stdout is not None
            serial_task = asyncio.create_task(
                _stream_serial_output(proc.stdout, serial_log, args.console_stdout)
            )
            try:
                if args.timeout is not None:
                    vm_exit_code = await asyncio.wait_for(proc.wait(), timeout=args.timeout)
                else:
                    vm_exit_code = await proc.wait()
            except asyncio.TimeoutError:
                timed_out = True
                print("[mini_agent_runner] Timeout reached; terminating VM.", flush=True)
                proc.terminate()
                try:
                    vm_exit_code = await asyncio.wait_for(proc.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    vm_exit_code = await proc.wait()
            guest_cmd_exit_code = await serial_task

        if args.extract_workspace is not None:
            extract_workspace_ext4(workspace_ext4, args.extract_workspace)
            print(
                f"[mini_agent_runner] Extracted workspace -> {args.extract_workspace}",
                flush=True,
            )

        return 124 if timed_out else (guest_cmd_exit_code if guest_cmd_exit_code is not None else (vm_exit_code or 0))
    finally:
        await llm_proxy.stop()
        await egress_proxy.stop()
        meta = {
            "started_at": started_at,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "run_dir": str(run_dir),
            "proxies_only": bool(args.proxies_only),
            "upstream_url": args.upstream_url,
            "timed_out": timed_out,
            "vm_exit_code": vm_exit_code,
            "guest_cmd_exit_code": guest_cmd_exit_code,
            "workspace": workspace_info,
            "qemu_cmd": qemu_cmd,
            "budget": budget.snapshot(),
            "logs": {
                "llm_jsonl": str(llm_log),
                "egress_jsonl": str(egress_log),
                "serial_log": str(run_dir / "serial.log") if not args.proxies_only and not args.interactive else None,
            },
        }
        meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_async(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
