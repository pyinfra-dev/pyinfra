import json
import shlex
import subprocess
from time import sleep
from uuid import uuid4

import pytest


def _wait_for_agent(name):
    for _ in range(60):
        result = subprocess.run(
            f"incus exec {shlex.quote(name)} -- true",
            shell=True,
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            return
        sleep(1)
    raise AssertionError(f"Incus agent did not become ready on {name}")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_incus
def test_int_incus_command_and_template(helpers, tmp_path):
    name = f"pyinfra-incus-{uuid4().hex}"
    helpers.run(f"incus launch images:alpine/3.25 {name}")

    try:
        helpers.run_check_output(
            f"pyinfra -y -v @incus/{name} server.shell 'echo incus-ok'",
            expected_lines=["incus-ok", rf"@incus/{name}\s+Success"],
        )

        template = tmp_path / "template.j2"
        template.write_text("hello incus\n")
        command = (
            f"pyinfra -y -v @incus/{name} files.template "
            f"src={shlex.quote(str(template))} dest=/tmp/incus-test"
        )
        helpers.run_check_output(command, expected_lines=[rf"@incus/{name}\s+Success"])

        stdout, _ = helpers.run(f"incus exec {name} -- cat /tmp/incus-test")
        assert stdout == "hello incus\n"

        stdout, _ = helpers.run(f"incus exec {name} -- stat -c '%u:%g %a' /tmp/incus-test")
        assert stdout == "0:0 644\n"

        helpers.run_check_output(command, expected_lines=[rf"@incus/{name}\s+No changes"])
    finally:
        helpers.run(f"incus delete --force {name}")


def _supports_vms():
    result = subprocess.run(
        ["incus", "query", "/1.0"],
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode != 0:
        return False
    driver = json.loads(result.stdout).get("environment", {}).get("driver", "")
    return "qemu" in driver


@pytest.mark.end_to_end
@pytest.mark.end_to_end_incus
def test_int_incus_vm(helpers):
    if not _supports_vms():
        pytest.skip("Incus has no VM support (qemu driver missing, often no /dev/kvm)")

    name = f"pyinfra-incus-vm-{uuid4().hex}"
    helpers.run(f"incus launch images:ubuntu/22.04/cloud {name} --vm")

    try:
        _wait_for_agent(name)
        helpers.run_check_output(
            f"pyinfra -y -v @incus/{name} server.shell 'echo incus-vm-ok'",
            expected_lines=["incus-vm-ok", rf"@incus/{name}\s+Success"],
        )
    finally:
        helpers.run(f"incus delete --force {name}")
