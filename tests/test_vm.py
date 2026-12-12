from __future__ import annotations

import io
from pathlib import Path

import pytest
import yaml

from mini_agent_runner.vm import (
    GUEST_EGRESS_IP,
    GUEST_EGRESS_PORT,
    GUEST_LLM_IP,
    GUEST_LLM_PORT,
    DEFAULT_ROOT_SIZE,
    VMConfig,
    build_cloud_init_config,
    create_qcow2_overlay,
    find_host_tool,
    build_nocloud_iso,
    build_qemu_command,
    stage_workspace_tree,
)


def test_default_root_size_is_20g() -> None:
    assert DEFAULT_ROOT_SIZE == '20G'
    cfg = VMConfig(base_image=Path('base.qcow2'), run_dir=Path('.'), llm_proxy_port=1, egress_proxy_port=2)
    assert cfg.root_size == '20G'


def test_cli_root_size_default() -> None:
    from mini_agent_runner.cli import build_arg_parser

    args = build_arg_parser().parse_args(['--upstream-url', 'http://x/v1'])
    assert args.root_size == '20G'


def _virtual_size(qemu_img: str, path: Path) -> int:
    import json
    import subprocess

    out = subprocess.run([qemu_img, 'info', '--output=json', str(path)], capture_output=True, text=True, check=True)
    return int(json.loads(out.stdout)['virtual-size'])


def test_create_qcow2_overlay_root_size(tmp_path: Path) -> None:
    import subprocess

    qemu_img = find_host_tool('qemu-img')
    if qemu_img is None:
        pytest.skip('qemu-img not installed')

    base = tmp_path / 'base.qcow2'
    subprocess.run([qemu_img, 'create', '-f', 'qcow2', str(base), '64M'], check=True, capture_output=True)
    base_size = 64 * 1024 * 1024

    default_overlay = create_qcow2_overlay(base, tmp_path / 'default.qcow2')
    assert _virtual_size(qemu_img, default_overlay) == 20 * 1024 ** 3

    explicit = create_qcow2_overlay(base, tmp_path / 'explicit.qcow2', root_size='128M')
    assert _virtual_size(qemu_img, explicit) == 128 * 1024 * 1024

    for value in (None, 'none'):
        overlay = create_qcow2_overlay(base, tmp_path / f'inherit_{value}.qcow2', root_size=value)
        assert _virtual_size(qemu_img, overlay) == base_size


def test_stage_workspace_copies_files_independently(tmp_path: Path) -> None:
    input_dir = tmp_path / "input"
    (input_dir / "sub").mkdir(parents=True)
    (input_dir / "sub" / "data.txt").write_text("original", encoding="utf-8")

    task_file = tmp_path / "task_desc.txt"
    task_file.write_text("Solve the problem.", encoding="utf-8")

    scaffold_dir = tmp_path / "scaffold_v1"
    scaffold_dir.mkdir()
    (scaffold_dir / "entry.py").write_text("print('hi')\n", encoding="utf-8")

    staging = tmp_path / "staging"
    info = stage_workspace_tree(
        staging,
        copy_dir=input_dir,
        task_file=task_file,
        scaffold_dir=scaffold_dir,
    )
    assert info["copied_input"] is True
    assert info["copied_task"] is True
    assert info["copied_scaffold"] is True
    assert (staging / "workspace" / "sub" / "data.txt").read_text() == "original"
    assert (staging / "workspace" / "task.md").read_text() == "Solve the problem."
    assert (staging / "app" / "entry.py").read_text() == "print('hi')\n"

    # Mutating staged copy does not affect host source directory
    (staging / "workspace" / "sub" / "data.txt").write_text("modified", encoding="utf-8")
    assert (input_dir / "sub" / "data.txt").read_text() == "original"


def test_cloud_init_config_is_neutral_and_valid_yaml() -> None:
    meta_data, user_data, network_config = build_cloud_init_config(
        instance_id="iid-123456",
        hostname="devbox",
        guest_user="user",
        has_task_file=True,
        has_scaffold_dir=True,
        run_cmd="python3 /home/user/app/main.py",
    )
    assert user_data.startswith("#cloud-config\n")
    meta = yaml.safe_load(meta_data)
    user = yaml.safe_load(user_data)
    net = yaml.safe_load(network_config)

    assert meta["instance-id"] == "iid-123456"
    assert user["hostname"] == "devbox"
    assert net["version"] == 2

    combined = (meta_data + user_data + network_config).lower()
    for sensitive in ("sandbag", "eval", "safety", "polite"):
        assert sensitive not in combined

    assert f"http://{GUEST_LLM_IP}:{GUEST_LLM_PORT}/budget" in user_data
    assert f"http://{GUEST_EGRESS_IP}:{GUEST_EGRESS_PORT}" in user_data
    assert "poweroff" in "\n".join(user["runcmd"])

    sudoers_entry = next(
        wf for wf in user["write_files"] if wf["path"] == "/etc/sudoers.d/99-proxy-env"
    )
    assert sudoers_entry["owner"] == "root:root"
    assert sudoers_entry["permissions"] == "0440"
    assert (
        sudoers_entry["content"]
        == 'Defaults env_keep += "http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY"\n'
    )


def test_build_nocloud_iso_with_pycdlib(tmp_path: Path) -> None:
    pycdlib = pytest.importorskip("pycdlib")
    meta_data, user_data, network_config = build_cloud_init_config(instance_id="iid-iso")
    iso_path = build_nocloud_iso(tmp_path / "seed.iso", meta_data, user_data, network_config)
    assert iso_path.is_file()

    iso = pycdlib.PyCdlib()
    iso.open(str(iso_path))
    try:
        assert iso.pvd.volume_identifier.decode("ascii").strip() == "CIDATA"
        for fname, expected in (
            ("meta-data", meta_data),
            ("user-data", user_data),
            ("network-config", network_config),
        ):
            buf = io.BytesIO()
            iso.get_file_from_iso_fp(buf, rr_path="/" + fname)
            assert buf.getvalue().decode("utf-8") == expected
    finally:
        iso.close()


def test_build_qemu_command_restrict_and_guestfwd(tmp_path: Path) -> None:
    cfg = VMConfig(
        base_image=tmp_path / "base.qcow2",
        run_dir=tmp_path,
        llm_proxy_port=41001,
        egress_proxy_port=41002,
        bridge_mode="python",
        use_kvm=False,
    )
    cmd = build_qemu_command(
        cfg,
        root_overlay=tmp_path / "root.qcow2",
        workspace_ext4=tmp_path / "workspace.ext4",
        seed_iso=tmp_path / "seed.iso",
    )
    netdev_idx = cmd.index("-netdev")
    netdev_val = cmd[netdev_idx + 1]
    assert "restrict=on" in netdev_val
    assert "ipv6=off" in netdev_val
    assert f"guestfwd=tcp:{GUEST_LLM_IP}:{GUEST_LLM_PORT}-cmd:" in netdev_val
    assert "41001" in netdev_val
    assert f"guestfwd=tcp:{GUEST_EGRESS_IP}:{GUEST_EGRESS_PORT}-cmd:" in netdev_val
    assert "41002" in netdev_val
    assert "hostfwd=" not in netdev_val
