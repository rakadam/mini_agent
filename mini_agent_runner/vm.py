"""QEMU restrict=on VM launcher, NoCloud seed ISO builder, and rootless ext4 workspace tools."""

from __future__ import annotations

import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import yaml

GUEST_LLM_IP = "10.0.2.100"
GUEST_LLM_PORT = 8000
GUEST_EGRESS_IP = "10.0.2.101"
GUEST_EGRESS_PORT = 3128
WORKSPACE_LABEL = "workspace"
RUNNER_EXIT_MARKER = "__RUNNER_EXIT_CODE__="
DEFAULT_ROOT_SIZE = "20G"


@dataclass(frozen=True)
class VMConfig:
    base_image: Path
    run_dir: Path
    llm_proxy_port: int
    egress_proxy_port: int
    memory_mb: int = 4096
    cpus: int = 2
    workspace_size_mb: int = 2048
    root_size: Optional[str] = DEFAULT_ROOT_SIZE
    hostname: str = "devbox"
    guest_user: str = "user"
    task_file: Optional[Path] = None
    task_filename: str = "task.md"
    copy_dir: Optional[Path] = None
    scaffold_dir: Optional[Path] = None
    run_cmd: Optional[str] = None
    keep_alive: bool = False
    ssh_pubkey: Optional[Path] = None
    ssh_port: Optional[int] = None
    qemu_bin: str = "qemu-system-x86_64"
    bridge_mode: str = "auto"  # auto | socat | python
    use_kvm: Optional[bool] = None  # None = auto-detect /dev/kvm
    interactive: bool = False


def find_host_tool(name: str, extra_dirs: tuple[str, ...] = ("/sbin", "/usr/sbin")) -> Optional[str]:
    """Locate a host CLI utility, checking /sbin and /usr/sbin as well as PATH."""
    found = shutil.which(name)
    if found:
        return found
    for d in extra_dirs:
        candidate = Path(d) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _dir_size_bytes(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fp = Path(root) / fname
            if not fp.is_symlink():
                try:
                    total += fp.stat().st_size
                except OSError:
                    pass
    return total


def stage_workspace_tree(
    staging_dir: Path,
    *,
    copy_dir: Optional[Path] = None,
    task_file: Optional[Path] = None,
    task_filename: str = "task.md",
    scaffold_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Populate a staging directory with copied inputs (never live-mounted)."""
    workspace_dir = staging_dir / "workspace"
    workspace_dir.mkdir(parents=True, exist_ok=True)

    copied_input = False
    if copy_dir is not None:
        src = Path(copy_dir).resolve()
        if not src.is_dir():
            raise FileNotFoundError(f"--copy-dir does not exist or is not a directory: {src}")
        shutil.copytree(src, workspace_dir, dirs_exist_ok=True, symlinks=True)
        copied_input = True

    copied_task = False
    if task_file is not None:
        tf = Path(task_file).resolve()
        if not tf.is_file():
            raise FileNotFoundError(f"--task-file does not exist or is not a file: {tf}")
        shutil.copy2(tf, workspace_dir / task_filename)
        copied_task = True

    copied_scaffold = False
    if scaffold_dir is not None:
        sd = Path(scaffold_dir).resolve()
        if not sd.is_dir():
            raise FileNotFoundError(f"--scaffold-dir does not exist or is not a directory: {sd}")
        app_dir = staging_dir / "app"
        shutil.copytree(sd, app_dir, dirs_exist_ok=True, symlinks=True)
        copied_scaffold = True

    return {
        "copied_input": copied_input,
        "copied_task": copied_task,
        "copied_scaffold": copied_scaffold,
        "staged_bytes": _dir_size_bytes(staging_dir),
    }


def build_workspace_ext4(
    output_path: Path,
    *,
    size_mb: int = 2048,
    copy_dir: Optional[Path] = None,
    task_file: Optional[Path] = None,
    task_filename: str = "task.md",
    scaffold_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Build a per-run ext4 workspace volume rootlessly via `mke2fs -d`."""
    mke2fs = find_host_tool("mke2fs")
    if not mke2fs:
        raise RuntimeError(
            "mke2fs not found (install e2fsprogs). Needed to build the rootless ext4 workspace disk."
        )

    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    with tempfile.TemporaryDirectory(prefix="mini_agent_stage_") as tmp:
        staging_dir = Path(tmp)
        info = stage_workspace_tree(
            staging_dir,
            copy_dir=copy_dir,
            task_file=task_file,
            task_filename=task_filename,
            scaffold_dir=scaffold_dir,
        )
        staged_mb = (info["staged_bytes"] // (1024 * 1024)) + 1
        effective_mb = max(int(size_mb), staged_mb + 256, 64)

        with output_path.open("wb") as fp:
            fp.truncate(effective_mb * 1024 * 1024)

        cmd = [
            mke2fs,
            "-t",
            "ext4",
            "-d",
            str(staging_dir),
            "-L",
            WORKSPACE_LABEL,
            "-m",
            "0",
            "-q",
            "-F",
            str(output_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(
                f"mke2fs failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )

        info["image_size_mb"] = effective_mb
        info["image_path"] = str(output_path)
        return info


def extract_workspace_ext4(ext4_path: Path, output_dir: Path) -> None:
    """Rootlessly extract /workspace from workspace.ext4 using e2fsprogs debugfs."""
    debugfs = find_host_tool("debugfs")
    if not debugfs:
        raise RuntimeError(
            "debugfs not found (install e2fsprogs). Needed for rootless workspace extraction."
        )
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    # debugfs rdump writes the source directory into output_dir
    cmd = [debugfs, "-R", f"rdump /workspace {output_dir}", str(ext4_path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"debugfs extraction failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )


def create_qcow2_overlay(
    base_image: Path,
    overlay_path: Path,
    *,
    root_size: Optional[str] = DEFAULT_ROOT_SIZE,
) -> Path:
    """Create a copy-on-write qcow2 overlay backed by base_image."""
    qemu_img = find_host_tool("qemu-img")
    if not qemu_img:
        raise RuntimeError("qemu-img not found (install qemu-utils).")

    base_abs = Path(base_image).resolve()
    if not base_abs.is_file():
        raise FileNotFoundError(f"Base VM image not found: {base_abs}")

    overlay_path = Path(overlay_path)
    overlay_path.parent.mkdir(parents=True, exist_ok=True)
    if overlay_path.exists():
        overlay_path.unlink()

    cmd = [
        qemu_img,
        "create",
        "-f",
        "qcow2",
        "-b",
        str(base_abs),
        "-F",
        "qcow2",
        str(overlay_path),
    ]
    normalized_size = (root_size or "").strip()
    if normalized_size and normalized_size.lower() != "none":
        cmd.append(normalized_size)

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"qemu-img create failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return overlay_path


def build_cloud_init_config(
    *,
    instance_id: str,
    hostname: str = "devbox",
    guest_user: str = "user",
    has_task_file: bool = False,
    task_filename: str = "task.md",
    has_scaffold_dir: bool = False,
    run_cmd: Optional[str] = None,
    keep_alive: bool = False,
    ssh_pubkey_text: Optional[str] = None,
) -> tuple[str, str, str]:
    """Generate neutral cloud-init NoCloud (meta-data, user-data, network-config) strings."""
    llm_base = f"http://{GUEST_LLM_IP}:{GUEST_LLM_PORT}"
    egress_url = f"http://{GUEST_EGRESS_IP}:{GUEST_EGRESS_PORT}"
    no_proxy = f"127.0.0.1,localhost,{GUEST_LLM_IP},{GUEST_EGRESS_IP}"
    home_dir = f"/home/{guest_user}"
    workspace_mount = f"{home_dir}/workspace"
    app_mount = f"{home_dir}/app"

    env_vars = {
        "HTTP_PROXY": egress_url,
        "HTTPS_PROXY": egress_url,
        "http_proxy": egress_url,
        "https_proxy": egress_url,
        "NO_PROXY": no_proxy,
        "no_proxy": no_proxy,
        "LLM_API_BASE": llm_base,
        "LLM_BUDGET_URL": f"{llm_base}/budget",
        "OPENAI_BASE_URL": f"{llm_base}/v1",
        "OPENAI_API_KEY": "local-proxy",
        "WORKSPACE_DIR": workspace_mount,
    }
    if has_task_file:
        env_vars["TASK_FILE"] = f"{workspace_mount}/{task_filename}"
    if has_scaffold_dir:
        env_vars["APP_DIR"] = app_mount

    env_lines = [f'{k}="{v}"' for k, v in env_vars.items()]
    profile_lines = [f'export {k}="{v}"' for k, v in env_vars.items()]
    apt_proxy_conf = (
        f'Acquire::http::Proxy "{egress_url}/";\n'
        f'Acquire::https::Proxy "{egress_url}/";\n'
    )

    mount_script_lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "mkdir -p /mnt/data",
        f"if [ -e /dev/disk/by-label/{WORKSPACE_LABEL} ]; then",
        f"  mount /dev/disk/by-label/{WORKSPACE_LABEL} /mnt/data",
        "elif [ -e /dev/vdb ]; then",
        "  mount /dev/vdb /mnt/data",
        "fi",
        f"mkdir -p /mnt/data/workspace {workspace_mount}",
        f"mount --bind /mnt/data/workspace {workspace_mount}",
        f"chown -R {guest_user}:{guest_user} /mnt/data/workspace {workspace_mount}",
        "if [ -d /mnt/data/app ]; then",
        f"  mkdir -p {app_mount}",
        f"  mount --bind /mnt/data/app {app_mount}",
        f"  chown -R {guest_user}:{guest_user} /mnt/data/app {app_mount}",
        "fi",
    ]

    write_files: list[dict[str, Any]] = [
        {
            "path": "/etc/profile.d/devbox_env.sh",
            "permissions": "0644",
            "content": "\n".join(profile_lines) + "\n",
        },
        {
            "path": "/etc/apt/apt.conf.d/99proxy",
            "permissions": "0644",
            "content": apt_proxy_conf,
        },
        {
            "path": "/etc/sudoers.d/99-proxy-env",
            "owner": "root:root",
            "permissions": "0440",
            "content": 'Defaults env_keep += "http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY"\n',
        },
        {
            "path": "/usr/local/sbin/setup_workspace.sh",
            "permissions": "0755",
            "content": "\n".join(mount_script_lines) + "\n",
        },
    ]

    runcmd: list[str] = [
        "cat <<'EOF' >> /etc/environment\n" + "\n".join(env_lines) + "\nEOF",
        "/usr/local/sbin/setup_workspace.sh",
    ]

    if run_cmd:
        runner_script = "\n".join(
            [
                "#!/usr/bin/env bash",
                "set -uo pipefail",
                "source /etc/profile.d/devbox_env.sh",
                f"cd {shlex.quote(workspace_mount)}",
                "set +e",
                run_cmd,
                "RC=$?",
                "echo \"${RC}\" > /mnt/data/.runner_exit_code || true",
                f'echo "{RUNNER_EXIT_MARKER}${{RC}}"',
                "sync",
                "exit ${RC}",
            ]
        ) + "\n"
        write_files.append(
            {
                "path": "/usr/local/bin/run_job.sh",
                "permissions": "0755",
                "content": runner_script,
            }
        )
        run_line = (
            f"su - {shlex.quote(guest_user)} -c '/usr/local/bin/run_job.sh' "
            "2>&1 | tee /dev/ttyS0 || true"
        )
        runcmd.append(run_line)
        runcmd.append("sync")
        if not keep_alive:
            runcmd.append("poweroff")
    else:
        runcmd.append(f'echo "devbox ready (workspace={workspace_mount})" > /dev/ttyS0 || true')

    user_entry: dict[str, Any] = {
        "name": guest_user,
        "groups": "sudo",
        "shell": "/bin/bash",
        "sudo": "ALL=(ALL) NOPASSWD:ALL",
        "lock_passwd": True,
    }
    if ssh_pubkey_text:
        user_entry["ssh_authorized_keys"] = [ssh_pubkey_text.strip()]

    user_data_dict: dict[str, Any] = {
        "hostname": hostname,
        "manage_etc_hosts": True,
        "users": [user_entry],
        "write_files": write_files,
        "runcmd": runcmd,
    }

    meta_data_dict = {
        "instance-id": instance_id,
        "local-hostname": hostname,
    }

    network_config_dict = {
        "version": 2,
        "ethernets": {
            "default": {
                "match": {"name": "en*"},
                "dhcp4": True,
                "dhcp6": False,
            }
        },
    }

    meta_data = yaml.safe_dump(meta_data_dict, sort_keys=False)
    user_data = "#cloud-config\n" + yaml.safe_dump(user_data_dict, sort_keys=False)
    network_config = yaml.safe_dump(network_config_dict, sort_keys=False)
    return meta_data, user_data, network_config


def build_nocloud_iso(
    output_path: Path,
    meta_data: str,
    user_data: str,
    network_config: str,
) -> Path:
    """Create a cloud-init NoCloud ISO (volid CIDATA) using pycdlib (fallback genisoimage)."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        output_path.unlink()

    files = {
        "meta-data": meta_data.encode("utf-8"),
        "user-data": user_data.encode("utf-8"),
        "network-config": network_config.encode("utf-8"),
    }

    try:
        import pycdlib  # type: ignore

        iso = pycdlib.PyCdlib()
        iso.new(
            interchange_level=3,
            joliet=3,
            rock_ridge="1.09",
            vol_ident="CIDATA",
        )
        for fname, content in files.items():
            iso_name = "/" + fname.upper().replace("-", "_") + ";1"
            iso.add_fp(
                io.BytesIO(content),
                len(content),
                iso_path=iso_name,
                joliet_path="/" + fname,
                rr_name=fname,
            )
        iso.write(str(output_path))
        iso.close()
        return output_path
    except ImportError:
        iso_tool = find_host_tool("genisoimage") or find_host_tool("mkisofs")
        if not iso_tool:
            raise RuntimeError(
                "pycdlib is not installed and neither genisoimage nor mkisofs was found."
            )
        with tempfile.TemporaryDirectory(prefix="mini_agent_iso_") as tmp:
            tmp_dir = Path(tmp)
            for fname, content in files.items():
                (tmp_dir / fname).write_bytes(content)
            cmd = [
                iso_tool,
                "-output",
                str(output_path),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(tmp_dir / "user-data"),
                str(tmp_dir / "meta-data"),
                str(tmp_dir / "network-config"),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"{iso_tool} failed (rc={proc.returncode}): {proc.stderr.strip()}"
                )
        return output_path


def guestfwd_bridge_command(port: int, mode: str = "auto") -> str:
    """Return a comma-free command string for QEMU SLIRP guestfwd -cmd:."""
    if mode not in ("auto", "socat", "python"):
        raise ValueError(f"Invalid bridge mode: {mode}")
    if mode in ("auto", "socat"):
        socat = find_host_tool("socat")
        if socat:
            return f"{socat} STDIO TCP:127.0.0.1:{port}"
        if mode == "socat":
            raise RuntimeError("--bridge socat requested, but socat was not found in PATH")
    return f"{sys.executable} -m mini_agent_runner.tcp_bridge 127.0.0.1 {port}"


def kvm_available() -> bool:
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)


def build_qemu_command(
    cfg: VMConfig,
    *,
    root_overlay: Path,
    workspace_ext4: Path,
    seed_iso: Path,
) -> list[str]:
    """Assemble the QEMU command line with restrict=on and multi-connection guestfwd."""
    llm_bridge = guestfwd_bridge_command(cfg.llm_proxy_port, mode=cfg.bridge_mode)
    egress_bridge = guestfwd_bridge_command(cfg.egress_proxy_port, mode=cfg.bridge_mode)

    netdev_parts = [
        "user",
        "id=net0",
        "restrict=on",
        "ipv6=off",
        f"guestfwd=tcp:{GUEST_LLM_IP}:{GUEST_LLM_PORT}-cmd:{llm_bridge}",
        f"guestfwd=tcp:{GUEST_EGRESS_IP}:{GUEST_EGRESS_PORT}-cmd:{egress_bridge}",
    ]
    if cfg.ssh_port:
        netdev_parts.append(f"hostfwd=tcp:127.0.0.1:{cfg.ssh_port}-:22")

    use_kvm = kvm_available() if cfg.use_kvm is None else cfg.use_kvm

    cmd: list[str] = [cfg.qemu_bin]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-cpu", "max"])

    cmd.extend(
        [
            "-m",
            str(cfg.memory_mb),
            "-smp",
            str(cfg.cpus),
            "-drive",
            f"file={root_overlay},if=virtio,format=qcow2",
            "-drive",
            f"file={workspace_ext4},if=virtio,format=raw",
            "-cdrom",
            str(seed_iso),
            "-netdev",
            ",".join(netdev_parts),
            "-device",
            "virtio-net-pci,netdev=net0",
            "-no-reboot",
        ]
    )

    if cfg.interactive:
        cmd.append("-nographic")
    else:
        cmd.extend(["-display", "none", "-serial", "stdio", "-monitor", "none"])

    return cmd
