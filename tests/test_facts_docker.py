"""
Shell-level checks for the commands ``pyinfra.facts.docker`` generates.

The fixtures under ``tests/facts`` pin the command string and mock its output,
so they cannot observe a command's exit status or how it resolves paths at
runtime. These tests execute the generated commands in a scratch environment
instead, which is what pyinfra needs: it fails the host on any non-zero fact
command.
"""

import os
import shutil
import stat
import subprocess

import pytest

from pyinfra.facts.docker import DockerAuths, DockerNetworks

pytestmark = pytest.mark.skipif(not shutil.which("sh"), reason="sh is not installed")

# Every auth-file variable is pinned to an empty value so a test only sees the
# files it creates itself; ``HOME`` and ``XDG_RUNTIME_DIR`` are overridden per
# test with a scratch directory.
SCRATCH_ENV = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "HOME": "",
    "XDG_RUNTIME_DIR": "",
    "XDG_CONFIG_HOME": "",
    "REGISTRY_AUTH_FILE": "",
    "DOCKER_CONFIG": "",
}


def _write(path, registry: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'{{"auths": {{"{registry}": {{"auth": "eA=="}}}}}}')


def _run(
    command: str, env: dict[str, str], *, trace: bool = False
) -> subprocess.CompletedProcess[str]:
    argv = ["sh", "-x", "-c", command] if trace else ["sh", "-c", command]
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)


def _env(tmp_path, **overrides: str) -> dict[str, str]:
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    return {**SCRATCH_ENV, "HOME": str(tmp_path), "XDG_RUNTIME_DIR": str(runtime), **overrides}


def _auths(tmp_path, *, merged: bool = True, **env: str) -> list[str]:
    fact = DockerAuths()
    result = _run(fact.command(docker_cmd="podman", merged=merged), _env(tmp_path, **env))
    assert result.returncode == 0, f"fact command exited {result.returncode}: {result.stderr}"
    return fact.process([result.stdout])


@pytest.mark.parametrize("merged", [True, False])
def test_missing_auth_files_succeed(tmp_path, merged):
    # pyinfra fails the host on a non-zero fact command, so "not logged in
    # anywhere yet" must not be an error.
    assert _auths(tmp_path, merged=merged) == []


@pytest.mark.parametrize("merged", [True, False])
def test_runtime_auth_file_is_read(tmp_path, merged):
    runtime = tmp_path / "runtime"
    _write(runtime / "containers" / "auth.json", "reg.io")
    assert _auths(tmp_path, merged=merged) == ["reg.io"]


def test_xdg_config_home_is_searched_only_when_merging(tmp_path):
    _write(tmp_path / "config" / "containers" / "auth.json", "regC.io")
    assert _auths(tmp_path, merged=True, XDG_CONFIG_HOME=str(tmp_path / "config")) == ["regC.io"]
    assert _auths(tmp_path, merged=False, XDG_CONFIG_HOME=str(tmp_path / "config")) == []


@pytest.mark.parametrize("merged", [True, False])
def test_docker_config_selects_a_single_file(tmp_path, merged):
    # `systemContextWithOptions` maps DOCKER_CONFIG to DockerCompatAuthFilePath,
    # which makes c/image treat the path as user-specified and skip every
    # fallback - including the runtime auth file.
    _write(tmp_path / "docker" / "config.json", "regB.io")
    _write(tmp_path / "runtime" / "containers" / "auth.json", "regA.io")
    env = {"DOCKER_CONFIG": str(tmp_path / "docker")}
    assert _auths(tmp_path, merged=merged, **env) == ["regB.io"]


@pytest.mark.parametrize("merged", [True, False])
def test_registry_auth_file_selects_a_single_file(tmp_path, merged):
    # REGISTRY_AUTH_FILE wins over DOCKER_CONFIG and likewise suppresses the
    # fallbacks, so a registry recorded only in the Docker-compatible file is
    # invisible to Podman.
    (tmp_path / "empty.json").write_text("{}")
    _write(tmp_path / "docker" / "config.json", "regB.io")
    env = {
        "REGISTRY_AUTH_FILE": str(tmp_path / "empty.json"),
        "DOCKER_CONFIG": str(tmp_path / "docker"),
    }
    assert _auths(tmp_path, merged=merged, **env) == []


@pytest.mark.skipif(
    os.name == "nt",
    reason="chmod does not prevent reading on Windows, so the test would pass for the wrong reason",
)
def test_unreadable_auth_file_is_skipped(tmp_path):
    # An auth file Podman is configured to read but cannot read is skipped
    # rather than failing the host - the same treatment a missing file gets -
    # and it must not stop the remaining files from being read.
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text('{"auths": {"regHidden.io": {"auth": "eA=="}}}')
    unreadable.chmod(0o000)
    readable = tmp_path / "runtime" / "containers" / "auth.json"
    readable.parent.mkdir(parents=True)
    _write(readable, "reg.io")
    env = {**SCRATCH_ENV, "HOME": str(tmp_path), "REGISTRY_AUTH_FILE": str(unreadable)}
    assert _run(DockerAuths().command(docker_cmd="podman"), env).returncode == 0


def _stub_cli(tmp_path, name: str) -> dict[str, str]:
    """A CLI that lists nothing, so inspecting it with no ids is an error."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / name
    stub.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '  "network ls") exit 0 ;;\n'
        '  "network inspect") echo "requires at least 1 argument" >&2; exit 1 ;;\n'
        "esac\n"
        "exit 0\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)
    return {**SCRATCH_ENV, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}


@pytest.mark.parametrize("docker_cmd", ["docker", "podman"])
def test_empty_network_list_succeeds(tmp_path, docker_cmd):
    # An empty `network ls -q` leaves the inspect with no ids, which both
    # Docker and Podman reject; the fact must still report "no networks".
    command = DockerNetworks().command(docker_cmd=docker_cmd)
    result = subprocess.run(
        ["sh", "-c", command],
        env=_stub_cli(tmp_path, docker_cmd),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"
    assert DockerNetworks().process([result.stdout]) == []


@pytest.mark.skipif(
    not hasattr(os, "getuid"),
    reason="the per-UID auth path check requires os.getuid, which Windows lacks",
)
def test_unset_xdg_runtime_dir_resolves_the_per_uid_path(tmp_path):
    # c/image's defaultPerUIDPathFormat is "/run/containers/%d/auth.json"; the
    # path must not gain an extra "containers" segment.
    command = DockerAuths().command(docker_cmd="podman", merged=False)
    result = _run(command, _env(tmp_path, XDG_RUNTIME_DIR=""), trace=True)
    per_uid_path = f"/run/containers/{os.getuid()}/auth.json"
    assert result.returncode == 0, result.stderr
    assert per_uid_path in result.stderr
