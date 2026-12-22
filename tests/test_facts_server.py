import shutil
import subprocess
from unittest.mock import patch

import pytest

from pyinfra.facts.server import Users


@pytest.mark.skipif(not shutil.which("dash"), reason="dash is not installed")
@pytest.mark.parametrize("getent", [None, "/usr/bin/getent"])
def test_users_command_dash_syntax(getent):
    with patch("pyinfra.facts.server.host") as host:
        host.get_fact.side_effect = ["Linux", getent]
        command = Users().command()

    # Text mode would turn LF into CRLF on Windows, breaking dash syntax.
    subprocess.run(["dash", "-n"], input=command.encode(), check=True)
