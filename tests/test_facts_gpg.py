import os
import subprocess
import sys
from unittest.mock import patch

import pytest

from pyinfra.facts.gpg import GpgKey, GpgKeyrings, GpgKeys, GpgSecretKeys
from pyinfra.operations import gpg as gpg_ops

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX /bin/sh")


def test_gpg_keyrings_command_does_not_execute_metacharacters(tmp_path):
    marker = tmp_path / "pwned"
    cmd = GpgKeyrings().command([f"{tmp_path}/$(touch {marker})"])

    subprocess.run(["/bin/sh", "-n"], input=cmd.get_raw_value().encode(), check=True)
    subprocess.run(["/bin/sh", "-c", cmd.get_raw_value()], check=False)
    assert not marker.exists()
    assert GpgKeyrings().command([]).get_raw_value() == "true"


def test_gpg_sibling_facts_quote_metacharacters(tmp_path):
    marker = tmp_path / "pwned"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("gpg", "wget", "curl"):
        script = bin_dir / tool
        script.write_text("#!/bin/sh\nexit 0\n")
        script.chmod(0o755)

    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    commands = [
        GpgKey().command(f"{tmp_path}/$(touch {marker}).asc"),
        GpgKey().command(f"https://example.com/key?x=$(touch {marker})"),
        GpgKeys().command(f"{tmp_path}/$(touch {marker}).gpg"),
        GpgSecretKeys().command(f"{tmp_path}/$(touch {marker}).gpg"),
    ]
    for cmd in commands:
        raw = cmd.get_raw_value()
        subprocess.run(["/bin/sh", "-n"], input=raw.encode(), check=True)
        subprocess.run(["/bin/sh", "-c", raw], env=env, check=True)

    assert not marker.exists()


def test_gpg_key_remove_passes_metachar_dir_safely_to_keyrings(tmp_path):
    marker = tmp_path / "pwned"
    evil_dir = f"{tmp_path}/$(touch {marker})"

    with patch("pyinfra.operations.gpg.host") as mock_host:
        mock_host.get_fact.return_value = {}
        list(gpg_ops.key._inner(dest=f"{evil_dir}/key.gpg", keyid="0xABCDEF12", present=False))

    mock_host.get_fact.assert_called_once_with(GpgKeyrings, directories=[evil_dir])
    cmd = GpgKeyrings().command(mock_host.get_fact.call_args.kwargs["directories"])
    subprocess.run(["/bin/sh", "-c", cmd.get_raw_value()], check=False)
    assert not marker.exists()


def test_install_key_file_sh_script_copies_with_metacharacters(tmp_path):
    marker = tmp_path / "pwned"
    src_file = tmp_path / "src $(touch pwned).gpg"
    dest_file = tmp_path / "dest $(touch pwned).gpg"
    src_file.write_bytes(b"binary-keyring-data")

    with patch("pyinfra.operations.gpg.files.file._inner", return_value=iter(())):
        commands = list(
            gpg_ops._install_key_file(str(src_file), str(dest_file), dearmor=True, mode="0644")
        )

    assert len(commands) == 1
    subprocess.run(["/bin/sh", "-c", commands[0].get_raw_value()], cwd=tmp_path, check=True)
    assert dest_file.read_bytes() == b"binary-keyring-data"
    assert not marker.exists()
