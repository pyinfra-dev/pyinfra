from unittest.mock import patch

import asyncssh
import pytest

from pyinfra.connectors.ssh_util import expand_ssh_config


@pytest.mark.parametrize("separator", [" ", "\t"])
def test_multiple_include_patterns(tmp_path, separator):
    hosts = tmp_path / "hosts"
    hosts.mkdir()
    nested = hosts / "site_b"
    nested.mkdir()
    (hosts / "site_a.conf").write_text("Host site_a\n HostName a.example\n", encoding="utf-8")
    (nested / "site_b.conf").write_text("Host site_b\n Port 2222\n", encoding="utf-8")
    config_file = tmp_path / "config"
    config_file.write_text(f"Include hosts/*.conf{separator}hosts/*/*.conf\n", encoding="utf-8")

    with expand_ssh_config([str(config_file)]) as config:
        site_a = asyncssh.SSHClientConnectionOptions(host="site_a", config=config)
        site_b = asyncssh.SSHClientConnectionOptions(host="site_b", config=config)

    assert site_a.host == "a.example"
    assert site_b.port == 2222


def test_quoted_include_and_pattern_order(tmp_path):
    first = tmp_path / "first config"
    first.write_text("Host target\n User first\n", encoding="utf-8")
    second = tmp_path / "second"
    second.write_text("Host target\n User second\n Port 2222\n", encoding="utf-8")
    config_file = tmp_path / "config"
    config_file.write_text('Include "first config" missing* second # comment\n', encoding="utf-8")

    with expand_ssh_config([str(config_file)]) as config:
        options = asyncssh.SSHClientConnectionOptions(host="target", config=config)

    assert options.username == "first"
    assert options.port == 2222


def test_include_glob_lexical_order(tmp_path):
    first = tmp_path / "10-first.conf"
    second = tmp_path / "20-second.conf"
    first.write_text("Host target\n User first\n", encoding="utf-8")
    second.write_text("Host target\n User second\n", encoding="utf-8")
    config_file = tmp_path / "config"
    config_file.write_text("Include *.conf\n", encoding="utf-8")

    with patch(
        "pyinfra.connectors.ssh_util.glob.iglob",
        return_value=iter([str(second), str(first)]),
    ):
        with expand_ssh_config([str(config_file)]) as config:
            options = asyncssh.SSHClientConnectionOptions(host="target", config=config)

    assert options.username == "first"


def test_string_config_path(tmp_path):
    included = tmp_path / "included"
    included.write_text("Host target\n User included\n", encoding="utf-8")
    config_file = tmp_path / "config"
    config_file.write_text("Include included\n", encoding="utf-8")

    with expand_ssh_config(str(config_file)) as config:
        options = asyncssh.SSHClientConnectionOptions(host="target", config=config)

    assert options.username == "included"


def test_default_config_path_with_nested_include(tmp_path):
    config_dir = tmp_path / ".ssh"
    nested = config_dir / "nested"
    nested.mkdir(parents=True)
    default_config = config_dir / "config"
    default_config.write_text("Include nested/first.conf\n", encoding="utf-8")
    (nested / "first.conf").write_text(
        "Include second.conf\nHost target\n User first\n",
        encoding="utf-8",
    )
    (nested / "second.conf").write_text("Host target\n Port 2222\n", encoding="utf-8")

    with patch("pyinfra.connectors.ssh_util.DEFAULT_SSH_CONFIG_FILE", str(default_config)):
        with expand_ssh_config(()) as config:
            options = asyncssh.SSHClientConnectionOptions(host="target", config=config)

    assert options.username == "first"
    assert options.port == 2222
