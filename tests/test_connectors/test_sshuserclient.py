import logging
import os
import socket
import sys
from base64 import b64decode
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, mock_open, patch

import pytest
from packaging.requirements import Requirement
from paramiko import (
    BadHostKeyException,
    ECDSAKey,
    HostKeys,
    PKey,
    ProxyCommand,
    RSAKey,
    SSHException,
)
from paramiko import SSHClient as ParamikoClient
from paramiko.ed25519key import Ed25519Key

from pyinfra.connectors.sshuserclient import SSHClient
from pyinfra.connectors.sshuserclient.client import (
    AcceptNewPolicy,
    AskPolicy,
    PyinfraHostKeys,
    StrictPolicy,
    WarningPolicy,
    _ProxyCommand,
    get_host_keys,
    get_ssh_config,
)
from pyinfra.connectors.sshuserclient.config import FakeInvoke, SSHConfig

CERT_KEY_TYPE = "ssh-ed25519-cert-v01@openssh.com"


@pytest.fixture(autouse=True)
def _skip_local_fqdn_lookup():
    # paramiko resolves %l for every IdentityFile/Match exec value, even when unused, via
    # a reverse DNS lookup of the local hostname that can take ~35s to time out on CI
    with patch("paramiko.config.LazyFqdn.__str__", lambda self: ""):
        yield


SSH_CONFIG_DATA = """
# Comment
Host 127.0.0.1
    IdentityFile /id_rsa
    IdentityFile /id_rsa2
    User testuser
    Port 33
    ProxyCommand echo thing

Include other_file
"""

SSH_CONFIG_INLINE_COMMENTS = """
Host 127.0.0.1
    IdentityFile /id_rsa   # my main key
    User testuser # the test user
    Port 33 # custom port
"""

SSH_CONFIG_OTHER_FILE = """
Host 192.168.1.1
    User "otheruser"
    # ProxyCommand None # Commented to get test passing with Paramiko > 3
    ForwardAgent yes
    UserKnownHostsFile ~/.ssh/test3
"""

SSH_CONFIG_OTHER_FILE_PROXYJUMP = """
Host 192.168.1.2
    User "otheruser"
    ProxyJump nottestuser@127.0.0.1
    ForwardAgent yes
"""

SSH_CONFIG_PROXYJUMP_NONE = """
Host 192.168.1.4
    User otheruser
    ProxyJump none

Host 192.168.1.5
    User otheruser
    ProxyJump NONE
"""

SSH_CONFIG_PROXYJUMP_CONNECTTIMEOUT = """
Host jump
    HostName jump.example.com
    User jumpuser
    ConnectTimeout 7

Host device
    HostName 10.0.0.170
    ProxyJump jump
    ConnectTimeout 5
    User deviceuser
"""

SSH_CONFIG_NESTED_PROXYJUMP = """
Host first
    HostName first.example.com
    User firstuser

Host hop
    HostName 127.0.0.1
    User hopuser
    ProxyJump first

Host target
    HostName target.example.com
    User targetuser
    ProxyJump hop
"""

SSH_CONFIG_PROXYJUMP_ALIAS_HOPS = """
Host first
    HostName 10.10.10.1
    User network

Host second
    HostName 10.20.20.2
    User network

Host relay
    HostName 127.0.0.1
    User core
    Port 22205
    ProxyJump network@first,network@second

Host target
    HostName 127.0.0.1
    User z
    Port 13395
    ProxyJump network@first,network@second,core@relay
"""

SSH_CONFIG_CONNECTTIMEOUT = """
Host slowhost
    HostName slow.example.com
    User slowuser
    ConnectTimeout 12
"""

SSH_CONFIG_MULTIPLE_KNOWN_HOSTS = """
Host 192.168.1.3
    UserKnownHostsFile ~/.ssh/known_hosts ~/.ssh/known_hosts.infra ~/.ssh/known_hosts.webservers
"""

SSH_CONFIG_IDENTITY_AGENT = """
Host 10.0.0.1
    User agentuser
    IdentityAgent ~/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock
"""

SSH_CONFIG_IDENTITY_AGENT_NONE = """
Host 10.0.0.2
    User agentuser
    IdentityAgent none
"""

SSH_CONFIG_MATCH_EXEC_SUCCESS = """
Match exec true
    User match_exec_success
"""

SSH_CONFIG_MATCH_EXEC_FAILURE = """
User default_user
Match exec false
    User match_exec_failure
"""

BAD_SSH_CONFIG_DATA = """
&
"""

LOOPING_SSH_CONFIG_DATA = """
Include other_file
"""

# To ensure that we don't remove things from users hostfiles
# we should test that all modifications only append to the
# hostfile, and don't delete any data or comments.
EXAMPLE_KEY_1 = (
    "AAAAB3NzaC1yc2EAAAADAQABAAABgQCj7ndNxQowgcQnjshcLrqPEiiphnt+"
    "VTTvDP6mHBL9j1aNUkY4Ue1gvwnGLVlOhGeYrnZaMgRK6+PKCUXaDbC7qtbW8gIkhL7aGCsOr/"
    "C56SJMy/BCZfxd1nWzAOxSDPgVsmerOBYfNqltV9/hWCqBywINIR+5dIg6JTJ72pcEpEjcYgXk"
    "E2YEFXV1JHnsKgbLWNlhScqb2UmyRkQyytRLtL+38TGxkxCflmO+5Z8CSSNY7GidjMIZ7Q4zMj"
    "A2n1nGrlTDkzwDCsw+wqFPGQA179cnfGWOWRVruj16z6XyvxvjJwbz0wQZ75XK5tKSb7FNyeIE"
    "s4TT4jk+S4dhPeAUC5y+bDYirYgM4GC7uEnztnZyaVWQ7B381AK4Qdrwt51ZqExKbQpTUNn+Ej"
    "qoTwvqNj4kqx5QUCI0ThS/YkOxJCXmPUWZbhjpCg56i+2aB6CmK2JGhn57K5mj0MNdBXA4/Wnw"
    "H6XoPWJzK5Nyu2zB3nAZp+S5hpQs+p1vN1/wsjk="
)

KNOWN_HOSTS_EXAMPLE_DATA = f"""
# this is an important comment

# another comment after the newline

@cert-authority example-domain.lan ssh-rsa {EXAMPLE_KEY_1}

192.168.1.222 ssh-rsa {EXAMPLE_KEY_1}
"""


class TestSSHUserConfigMissing(TestCase):
    def setUp(self):
        get_ssh_config.cache = {}

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    @patch("socket.create_connection")
    @patch("socket.gethostbyname", return_value="192.0.2.11")
    @patch("socket.getaddrinfo", side_effect=socket.gaierror())
    def test_connect_with_fallback_resolution(self, lookup, resolve, create, connect, config):
        hostname = "node1.example.lan"

        def connect_with_socket(hostname, **kwargs):
            if "sock" not in kwargs:
                raise socket.gaierror()

        connect.side_effect = connect_with_socket
        SSHClient().connect(hostname)

        lookup.assert_called_once_with(hostname, 22, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, 0)
        resolve.assert_called_once_with(hostname)
        create.assert_called_once_with(("192.0.2.11", 22))
        assert connect.call_count == 2
        connect.assert_called_with(hostname, port=22, sock=create.return_value)

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    @patch("socket.create_connection")
    @patch("socket.gethostbyname", return_value="192.0.2.15")
    @patch("socket.getaddrinfo", side_effect=socket.gaierror())
    def test_connect_with_fallback_resolution_passes_timeout(
        self, lookup, resolve, create, connect, config
    ):
        hostname = "node5.example.lan"

        def connect_with_socket(hostname, **kwargs):
            if "sock" not in kwargs:
                raise socket.gaierror()

        connect.side_effect = connect_with_socket
        SSHClient().connect(hostname, timeout=9)

        create.assert_called_once_with(("192.0.2.15", 22), timeout=9)
        connect.assert_called_with(hostname, port=22, timeout=9, sock=create.return_value)

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch("socket.create_connection")
    @patch("socket.gethostbyname", return_value="192.0.2.12")
    @patch("socket.getaddrinfo", return_value=[])
    def test_connect_empty_getaddrinfo_paramiko_index_error(self, lookup, resolve, create, config):
        hostname = "node2.example.lan"
        real_connect = ParamikoClient.connect

        def connect_with_socket(client, hostname, **kwargs):
            if "sock" not in kwargs:
                # Real Paramiko: an empty getaddrinfo result raises IndexError.
                return real_connect(client, hostname, **kwargs)

        with patch(
            "pyinfra.connectors.sshuserclient.client.ParamikoClient.connect",
            autospec=True,
            side_effect=connect_with_socket,
        ) as connect:
            SSHClient().connect(hostname)

        assert lookup.call_count == 2
        resolve.assert_called_once_with(hostname)
        create.assert_called_once_with(("192.0.2.12", 22))
        assert connect.call_count == 2
        assert connect.call_args.kwargs == {"port": 22, "sock": create.return_value}

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch(
        "pyinfra.connectors.sshuserclient.client.ParamikoClient.connect",
        side_effect=IndexError(),
    )
    @patch("socket.create_connection")
    @patch("socket.gethostbyname", side_effect=socket.gaierror())
    @patch("socket.getaddrinfo", return_value=[])
    def test_connect_empty_getaddrinfo_no_fallback(self, lookup, resolve, create, connect, config):
        with pytest.raises(socket.gaierror, match="getaddrinfo returned no results"):
            SSHClient().connect("node3.example.lan")

        create.assert_not_called()
        assert connect.call_count == 1

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    @patch("socket.create_connection")
    @patch("socket.gethostbyname", return_value="192.0.2.14")
    @patch("socket.getaddrinfo", return_value=[])
    def test_connect_gaierror_then_empty_retry(self, lookup, resolve, create, connect, config):
        hostname = "node4.example.lan"

        def connect_with_socket(hostname, **kwargs):
            if "sock" not in kwargs:
                raise socket.gaierror()

        connect.side_effect = connect_with_socket
        SSHClient().connect(hostname)

        resolve.assert_called_once_with(hostname)
        create.assert_called_once_with(("192.0.2.14", 22))
        connect.assert_called_with(hostname, port=22, sock=create.return_value)

    @patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None)
    @patch(
        "pyinfra.connectors.sshuserclient.client.ParamikoClient.connect",
        side_effect=IndexError("unrelated"),
    )
    @patch("socket.create_connection")
    @patch(
        "socket.getaddrinfo",
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.15", 22))],
    )
    def test_connect_index_error_with_addresses_is_not_masked(
        self, lookup, create, connect, config
    ):
        with pytest.raises(IndexError, match="unrelated"):
            SSHClient().connect("node5.example.lan")

        create.assert_not_called()

    @patch(
        "pyinfra.connectors.sshuserclient.client.Path.exists",
        lambda self: False,
    )
    def test_load_ssh_config_no_exist(self):
        client = SSHClient()

        (
            _,
            config,
            forward_agent,
            missing_host_key_policy,
            host_keys_file,
            keep_alive,
            identity_agent,
        ) = client.parse_config(
            "127.0.0.1",
        )

        assert config.get("port") == 22
        assert identity_agent is None
        assert host_keys_file == (
            os.path.expanduser("~/.ssh/known_hosts"),
            os.path.expanduser("~/.ssh/known_hosts2"),
        )
        assert client._global_host_keys_files == (
            "/etc/ssh/ssh_known_hosts",
            "/etc/ssh/ssh_known_hosts2",
        )


@patch(
    "pyinfra.connectors.sshuserclient.client.Path.exists",
    lambda self: True,
)
@patch(
    "pyinfra.connectors.sshuserclient.config.glob.iglob",
    lambda path: ["other_file"],
)
@patch(
    "pyinfra.connectors.sshuserclient.config.Path.is_file",
    lambda self: True,
)
@patch(
    "pyinfra.connectors.sshuserclient.config.path.expanduser",
    lambda path: path,
)
@patch(
    "pyinfra.connectors.sshuserclient.config.path.isabs",
    lambda path: True,
)
class TestSSHUserConfig(TestCase):
    def setUp(self):
        get_ssh_config.cache = {}

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_DATA),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_OTHER_FILE),
        create=True,
    )
    def test_load_ssh_config(self):
        client = SSHClient()

        (
            _,
            config,
            forward_agent,
            missing_host_key_policy,
            host_keys_file,
            keep_alive,
            identity_agent,
        ) = client.parse_config(
            "127.0.0.1",
        )

        assert config.get("key_filename") == ["/id_rsa", "/id_rsa2"]
        assert config.get("username") == "testuser"
        assert config.get("port") == 33
        assert isinstance(config.get("sock"), ProxyCommand)
        assert forward_agent is False
        assert isinstance(missing_host_key_policy, AskPolicy)
        # OpenSSH defaults
        assert host_keys_file == ("~/.ssh/known_hosts", "~/.ssh/known_hosts2")
        assert client._global_host_keys_files == (
            "/etc/ssh/ssh_known_hosts",
            "/etc/ssh/ssh_known_hosts2",
        )
        assert identity_agent is None

        (
            _,
            other_config,
            forward_agent,
            missing_host_key_policy,
            host_keys_file,
            keep_alive,
            identity_agent,
        ) = client.parse_config("192.168.1.1")

        assert other_config.get("username") == "otheruser"
        assert forward_agent is True
        assert isinstance(missing_host_key_policy, AskPolicy)
        assert host_keys_file == ("~/.ssh/test3",)

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_INLINE_COMMENTS),
        create=True,
    )
    def test_load_ssh_config_inline_comments(self):
        """Test that inline comments are stripped from SSH config values (issue #1568)."""
        client = SSHClient()

        _, config, *_ = client.parse_config("127.0.0.1")

        assert config.get("key_filename") == ["/id_rsa"]
        assert config.get("username") == "testuser"
        assert config.get("port") == 33

    @pytest.mark.skipif(
        sys.platform.startswith("win"),
        reason="Match exec needs a unix shell",
    )
    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_MATCH_EXEC_SUCCESS),
        create=True,
    )
    @patch.dict(os.environ, {"SHELL": "/bin/sh"})
    def test_load_ssh_config_match_exec_success(self):
        """Test that successful `Match exec` block contents are applied."""
        client = SSHClient()

        _, config, *_ = client.parse_config("any-host")

        assert config.get("username") == "match_exec_success"

    @pytest.mark.skipif(
        sys.platform.startswith("win"),
        reason="Match exec needs a unix shell",
    )
    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_MATCH_EXEC_FAILURE),
        create=True,
    )
    @patch.dict(os.environ, {"SHELL": "/bin/sh"})
    def test_load_ssh_config_match_exec_failure(self):
        """Test that unsuccessful `Match exec` block contents are not applied."""
        client = SSHClient()

        _, config, *_ = client.parse_config("any-host")

        assert config.get("username") == "default_user"

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_DATA),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_MULTIPLE_KNOWN_HOSTS),
        create=True,
    )
    def test_load_ssh_config_multiple_known_hosts(self):
        """Test that multiple UserKnownHostsFile entries are parsed correctly (issue #1095)."""
        client = SSHClient()

        (
            _,
            config,
            forward_agent,
            missing_host_key_policy,
            host_keys_files,
            keep_alive,
            identity_agent,
        ) = client.parse_config("192.168.1.3")

        # Verify multiple known hosts files are parsed as a tuple
        assert host_keys_files == (
            "~/.ssh/known_hosts",
            "~/.ssh/known_hosts.infra",
            "~/.ssh/known_hosts.webservers",
        )
        assert client._global_host_keys_files == (
            "/etc/ssh/ssh_known_hosts",
            "/etc/ssh/ssh_known_hosts2",
        )

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_IDENTITY_AGENT),
        create=True,
    )
    def test_load_ssh_config_identity_agent(self):
        """Test that IdentityAgent is parsed from SSH config."""
        client = SSHClient()

        _, config, *_, identity_agent = client.parse_config("10.0.0.1")

        assert config.get("username") == "agentuser"
        assert identity_agent == "~/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_IDENTITY_AGENT_NONE),
        create=True,
    )
    def test_load_ssh_config_identity_agent_none(self):
        """Test that IdentityAgent set to 'none' is ignored."""
        client = SSHClient()

        _, config, *_, identity_agent = client.parse_config("10.0.0.2")

        assert config.get("username") == "agentuser"
        assert identity_agent is None

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=BAD_SSH_CONFIG_DATA),
        create=True,
    )
    def test_invalid_ssh_config(self):
        client = SSHClient()

        with self.assertRaises(Exception) as context:
            client.parse_config("127.0.0.1")

        assert context.exception.args[0] == "Unparsable line &"

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=LOOPING_SSH_CONFIG_DATA),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=LOOPING_SSH_CONFIG_DATA),
        create=True,
    )
    def test_include_loop_ssh_config(self):
        client = SSHClient()

        with self.assertRaises(Exception) as context:
            client.parse_config("127.0.0.1")

        assert context.exception.args[0] == "Include loop detected in ssh config file: other_file"

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_DATA),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_OTHER_FILE_PROXYJUMP),
        create=True,
    )
    @patch("pyinfra.connectors.sshuserclient.SSHClient.connect")
    @patch("pyinfra.connectors.sshuserclient.SSHClient.gateway")
    def test_load_ssh_config_proxyjump(self, fake_gateway, fake_ssh_connect):
        client = SSHClient()

        # Load the SSH config with ProxyJump configured
        _, config, forward_agent, *_ = client.parse_config(
            "192.168.1.2",
            {"port": 1022},
            ssh_config_file="other_file",
        )

        fake_ssh_connect.assert_called_once_with(
            "127.0.0.1",
            _pyinfra_ssh_config_file="other_file",
            port=33,
            sock=None,
            username="nottestuser",
        )
        fake_gateway.assert_called_once_with("192.168.1.2", 1022, "192.168.1.2", 1022, timeout=None)

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_PROXYJUMP_NONE),
        create=True,
    )
    @patch("pyinfra.connectors.sshuserclient.SSHClient.connect")
    @patch("pyinfra.connectors.sshuserclient.SSHClient.gateway")
    def test_load_ssh_config_proxyjump_none(self, fake_gateway, fake_ssh_connect):
        """Regression test for #1445: ``ProxyJump none`` disables jumping rather
        than jumping via a host literally called "none"."""
        client = SSHClient()

        _, config, *_ = client.parse_config("192.168.1.4")

        assert "sock" not in config
        fake_ssh_connect.assert_not_called()
        fake_gateway.assert_not_called()

        # OpenSSH compares the value case insensitively.
        _, config, *_ = client.parse_config("192.168.1.5")

        assert "sock" not in config
        fake_ssh_connect.assert_not_called()
        fake_gateway.assert_not_called()

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_CONNECTTIMEOUT),
        create=True,
    )
    def test_connecttimeout_sets_timeout_kwarg(self):
        """Regression test for #971: ``ConnectTimeout`` in ssh_config must be
        propagated so paramiko doesn't hang on its own default."""
        client = SSHClient()
        _, config, *_ = client.parse_config("slowhost")
        assert config.get("timeout") == 12

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_PROXYJUMP_CONNECTTIMEOUT),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_PROXYJUMP_CONNECTTIMEOUT),
        create=True,
    )
    @patch("pyinfra.connectors.sshuserclient.SSHClient.connect")
    @patch("pyinfra.connectors.sshuserclient.SSHClient.gateway")
    def test_proxyjump_propagates_connecttimeout(self, fake_gateway, fake_ssh_connect):
        """Regression test for #971: ``ConnectTimeout`` on both the target and
        the hop must be honored so neither the hop connect nor the direct-tcpip
        channel can hang forever."""
        client = SSHClient()

        _, config, *_ = client.parse_config("device")

        # Target's ConnectTimeout wins for the channel open.
        assert config.get("timeout") == 5
        # Hop connect receives the hop's own ConnectTimeout (7s, per its own
        # ssh_config block) rather than inheriting the target's 5s.
        fake_ssh_connect.assert_called_once()
        _, kwargs = fake_ssh_connect.call_args
        assert kwargs["timeout"] == 7
        # Channel open (gateway) uses the target's ConnectTimeout.
        fake_gateway.assert_called_once()
        _, gw_kwargs = fake_gateway.call_args
        assert gw_kwargs["timeout"] == 5

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_NESTED_PROXYJUMP),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_NESTED_PROXYJUMP),
        create=True,
    )
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    @patch("pyinfra.connectors.sshuserclient.SSHClient.gateway")
    def test_connect_preserves_nested_proxyjump_sock(self, fake_gateway, fake_paramiko_connect):
        fake_gateway.side_effect = ["inner-sock", "outer-sock"]

        client = SSHClient()
        client.connect("target")

        assert fake_paramiko_connect.call_args_list[1].args == ("127.0.0.1",)
        assert fake_paramiko_connect.call_args_list[1].kwargs["sock"] == "inner-sock"

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_PROXYJUMP_ALIAS_HOPS),
        create=True,
    )
    @patch(
        "pyinfra.connectors.sshuserclient.config.open",
        mock_open(read_data=SSH_CONFIG_PROXYJUMP_ALIAS_HOPS),
        create=True,
    )
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    @patch("pyinfra.connectors.sshuserclient.SSHClient.gateway")
    def test_connect_proxyjump_through_alias_hops(self, fake_gateway, fake_paramiko_connect):
        """Regression test for #2145: each ProxyJump channel must be opened to the
        next hop's ``HostName`` and to its ``Port`` as an integer, not to the alias."""
        client = SSHClient()
        client.connect("target")

        channel_targets = [call.args[2:4] for call in fake_gateway.call_args_list]
        assert channel_targets == [
            ("10.20.20.2", 22),
            ("127.0.0.1", 22205),
            # relay's own ProxyJump chain
            ("10.20.20.2", 22),
            ("127.0.0.1", 22205),
            ("127.0.0.1", 13395),
        ]
        assert all(type(port) is int for _, port in channel_targets)

    @patch("pyinfra.connectors.sshuserclient.client.open", mock_open(), create=True)
    @patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect")
    def test_test_paramiko_connect_kwargs(self, fake_paramiko_connect):
        client = SSHClient()
        client.connect("hostname", _pyinfra_ssh_paramiko_connect_kwargs={"test": "kwarg"})

        fake_paramiko_connect.assert_called_once_with(
            "hostname",
            port=22,
            test="kwarg",
        )

    def test_missing_hostkey(self):
        client = SSHClient()
        # Must be set to something for key saving
        client._host_keys_filename = ""
        policy = AskPolicy()
        example_hostname = "new_host"
        example_keytype = "ecdsa-sha2-nistp256"
        example_key = (
            "AAAAE2VjZHNhLXNoYTItbmlzdHAyNT"
            "YAAAAIbmlzdHAyNTYAAABBBHNp1NM"
            "ZjxPBuuKwIPfkVJqWaH3oUtW137kIW"
            "P4PlCyACt8zVIIimFhIpwRUidcf7jw"
            "VWPAJvfBjEPqewDApnZQ="
        )

        key = PKey.from_type_string(
            example_keytype,
            b64decode(example_key),
        )

        # Check if AskPolicy respects not importing and properly raises SSHException
        with self.subTest("Check user 'no'"):
            with patch("builtins.input", return_value="n"):
                self.assertRaises(
                    SSHException, lambda: policy.missing_host_key(client, example_hostname, key)
                )

        # Check if AskPolicy properly appends to hostfile
        with self.subTest("Check user 'yes'"):
            mock_data = mock_open(read_data=KNOWN_HOSTS_EXAMPLE_DATA)
            # Read mock hostfile
            with patch("pyinfra.connectors.sshuserclient.client.open", mock_data):
                with patch("paramiko.hostkeys.open", mock_data):
                    with patch("builtins.input", return_value="y"):
                        policy.missing_host_key(client, "new_host", key)

            # Assert that we appended correctly to the file
            write_call_args = mock_data.return_value.write.call_args
            # Ensure we only wrote once and then closed the handle.
            assert len(write_call_args) == 2
            # Ensure we wrote the correct content
            correct_output = f"{example_hostname} {example_keytype} {example_key}\n"
            assert write_call_args[0][0] == correct_output


@pytest.fixture
def _clear_ssh_config_cache():
    get_ssh_config.cache = {}
    yield
    get_ssh_config.cache = {}


def _write_ssh_config(config_path, host, **directives):
    body = [f"Host {host}"]
    for key, value in directives.items():
        body.append(f"    {key} {value}")
    config_path.write_text("\n".join(body) + "\n")


def test_parse_config_loads_cert_for_identityfile(
    ssh_ca_keypair, tmp_path, _clear_ssh_config_cache
):
    # ssh_config IdentityFile points at a key with an adjacent -cert.pub; the
    # cert must be attached and key_filename must be dropped so paramiko uses
    # the pkey we built.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_ca_keypair["user_key"]),
    )

    client = SSHClient()
    _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert "key_filename" not in cfg
    assert isinstance(cfg["pkey"], PKey)
    assert cfg["pkey"].public_blob is not None
    assert cfg["pkey"].public_blob.key_type == CERT_KEY_TYPE


def test_parse_config_honours_certificatefile_directive(
    ssh_ca_keypair, tmp_path, _clear_ssh_config_cache
):
    # CertificateFile in ssh_config overrides the implicit <key>-cert.pub
    # lookup. We copy the real cert to a different path and reference it.
    other_cert = tmp_path / "other-cert.pub"
    other_cert.write_bytes(ssh_ca_keypair["user_cert"].read_bytes())

    # Use a bare copy of the key so the implicit lookup would NOT find a cert.
    bare_key = tmp_path / "bare_ed25519"
    bare_key.write_bytes(ssh_ca_keypair["user_key"].read_bytes())

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(bare_key),
        CertificateFile=str(other_cert),
    )

    client = SSHClient()
    _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert "key_filename" not in cfg
    assert cfg["pkey"].public_blob is not None
    assert cfg["pkey"].public_blob.key_type == CERT_KEY_TYPE


def test_parse_config_explicit_pkey_wins_over_encrypted_identityfile(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # Regression for #1852: an explicit pyinfra ssh_key (already loaded into a
    # pkey using ssh_key_password) must win over an ssh_config IdentityFile. The
    # encrypted IdentityFile must not be loaded, so no passphrase prompt fires.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    sentinel = object()
    client = SSHClient()
    with patch("pyinfra.connectors.ssh_util.getpass", return_value="wrong") as fake_getpass:
        with patch("pyinfra.is_cli", True):
            _, cfg, *_ = client.parse_config(
                "myhost",
                {"pkey": sentinel},
                ssh_config_file=str(config_path),
            )

    fake_getpass.assert_not_called()
    assert cfg["pkey"] is sentinel


def test_parse_config_encrypted_identityfile_prompts_in_cli(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # Regression for #1917: under the CLI an encrypted ssh_config IdentityFile
    # must prompt for its passphrase, the way it did before 3.10.0.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with patch(
        "pyinfra.connectors.ssh_util.getpass",
        return_value=ssh_encrypted_key["passphrase"],
    ) as fake_getpass:
        with patch("pyinfra.is_cli", True):
            _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    fake_getpass.assert_called_once()
    assert isinstance(cfg["pkey"], PKey)
    assert "key_filename" not in cfg


def test_parse_config_uses_agent_key_for_encrypted_identityfile(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # Regression for #2066: when the agent already holds the matching key, do
    # not load/decrypt the encrypted IdentityFile (which would prompt for its
    # passphrase); pass the agent key straight through as pkey.
    key_path = ssh_encrypted_key["key"]
    pub_path = Path(str(key_path) + ".pub")
    blob = b64decode(pub_path.read_text(encoding="utf-8").split()[1], validate=True)

    agent_key = MagicMock()
    agent_key.asbytes.return_value = blob
    agent = MagicMock()
    agent.get_keys.return_value = (agent_key,)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(config_path, host="myhost", IdentityFile=str(key_path))

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=agent, create=True),
        patch("pyinfra.connectors.ssh_util.getpass") as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    fake_getpass.assert_not_called()
    assert cfg["pkey"] is agent_key
    assert "key_filename" not in cfg


def test_parse_config_encrypted_identityfile_wrong_passphrase_falls_through(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # A wrong passphrase must not blow up parse_config: fall back to the legacy
    # key_filename flow and let paramiko report the failure.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with patch("pyinfra.connectors.ssh_util.getpass", return_value="wrong"):
        with patch("pyinfra.is_cli", True):
            _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert "pkey" not in cfg
    assert cfg["key_filename"] == [str(ssh_encrypted_key["key"])]


def test_ssh_config_same_file_included_by_multiple_hosts(tmp_path):
    shared = tmp_path / "shared.config"
    shared.write_text("IdentitiesOnly yes\n")

    config_file = tmp_path / "config"
    config_file.write_text(
        f"Host one\n    User oneuser\n    Include {shared}\n"
        f"Host two\n    User twouser\n    Include {shared}\n"
    )

    config = SSHConfig()
    with open(config_file, encoding="utf-8") as f:
        config.parse(f)

    assert config.lookup("one")["user"] == "oneuser"
    assert config.lookup("one")["identitiesonly"] == "yes"
    assert config.lookup("two")["user"] == "twouser"
    assert config.lookup("two")["identitiesonly"] == "yes"


def test_get_host_keys_skips_unparsable_lines(tmp_path):
    # Regression for #1339: a line paramiko can't parse (here a @cert-authority
    # marker) must not throw away the rest of the file, otherwise known hosts
    # look unknown and get appended to known_hosts again on every run.
    example_hostname = "192.168.1.222"
    example_keytype = "ecdsa-sha2-nistp256"
    example_key = (
        "AAAAE2VjZHNhLXNoYTItbmlzdHAyNT"
        "YAAAAIbmlzdHAyNTYAAABBBHNp1NM"
        "ZjxPBuuKwIPfkVJqWaH3oUtW137kIW"
        "P4PlCyACt8zVIIimFhIpwRUidcf7jw"
        "VWPAJvfBjEPqewDApnZQ="
    )

    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        "# a comment\n"
        "\n"
        f"@cert-authority *.example.com ssh-rsa {EXAMPLE_KEY_1}\n"
        f"{example_hostname} {example_keytype} {example_key}\n"
    )

    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))

    keys = host_keys.lookup(example_hostname)
    assert keys is not None
    assert keys[example_keytype].get_base64() == example_key


def test_strict_policy_accepts_matching_cert_authority(ssh_ca_keypair, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    ca_public_key = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"@cert-authority 192.168.1.* {ca_public_key}\n")

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    StrictPolicy().missing_host_key(client, "192.168.1.236", server_key)


def test_strict_policy_accepts_matching_cert_authority_on_nondefault_port(ssh_ca_keypair, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    ca_public_key = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"@cert-authority 192.168.1.* {ca_public_key}\n")

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    StrictPolicy().missing_host_key(client, "[192.168.1.236]:2231", server_key)


def test_strict_policy_accepts_bracketed_cert_authority_on_nondefault_port(
    ssh_ca_keypair, tmp_path
):
    known_hosts = tmp_path / "known_hosts"
    ca_public_key = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"@cert-authority [192.168.1.236]:2231 {ca_public_key}\n")

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    StrictPolicy().missing_host_key(client, "[192.168.1.236]:2231", server_key)


def test_strict_policy_honors_bracketed_cert_authority_negation(ssh_ca_keypair, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    ca_public_key = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"@cert-authority *,![192.168.1.236]:2231 {ca_public_key}\n")

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    with pytest.raises(SSHException, match="No host key for"):
        StrictPolicy().missing_host_key(client, "[192.168.1.236]:2231", server_key)


def test_strict_policy_rejects_nonmatching_cert_authority(ssh_ca_keypair, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    ca_public_key = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().strip()
    known_hosts.write_text(f"@cert-authority 10.0.0.* {ca_public_key}\n")

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    with pytest.raises(SSHException, match="No host key for 192.168.1.236"):
        StrictPolicy().missing_host_key(client, "192.168.1.236", server_key)


def test_accept_new_pins_host_key_in_memory(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    key = RSAKey.generate(1024)

    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))
    client = SSHClient()
    client._host_keys = host_keys
    client._host_keys_filename = str(known_hosts)

    AcceptNewPolicy().missing_host_key(client, "newhost", key)

    assert host_keys.check("newhost", key)
    assert known_hosts.read_text().splitlines() == [f"newhost {key.get_name()} {key.get_base64()}"]

    # The memoized cache was cleared, so a reconnect reloads the accepted key
    # from disk and treats it as known.
    reloaded = get_host_keys((str(known_hosts),))
    assert reloaded.check("newhost", key)


def test_accept_new_pins_host_key_without_known_hosts_file():
    key = RSAKey.generate(1024)
    client = SSHClient()
    client._host_keys_filename = None

    AcceptNewPolicy().missing_host_key(client, "newhost", key)

    assert client._host_keys.check("newhost", key)


def test_revoked_key_is_not_trusted_and_is_rejected(tmp_path):
    known_key = RSAKey.generate(1024)
    revoked_key = RSAKey.generate(1024)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        f"known.example.com ssh-rsa {known_key.get_base64()}\n"
        f"revoked.example.com ssh-rsa {revoked_key.get_base64()}\n"
        f"@revoked revoked.example.com ssh-rsa {revoked_key.get_base64()}\n"
    )

    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))
    assert host_keys.lookup("revoked.example.com") is None
    assert host_keys.check("known.example.com", known_key)

    client = SSHClient()
    client._host_keys = host_keys
    for policy in (StrictPolicy(), AcceptNewPolicy(), AskPolicy(), WarningPolicy()):
        with pytest.raises(SSHException, match="revoked"):
            policy.missing_host_key(client, "revoked.example.com", revoked_key)

    # Accepting an unrelated key still works
    other_key = RSAKey.generate(1024)
    client._host_keys_filename = None
    AcceptNewPolicy().missing_host_key(client, "new.example.com", other_key)
    assert host_keys.check("new.example.com", other_key)


def test_revoked_key_scoped_to_host_pattern(tmp_path):
    revoked_key = RSAKey.generate(1024)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(f"@revoked bad.example.com ssh-rsa {revoked_key.get_base64()}\n")

    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))
    client = SSHClient()
    client._host_keys = host_keys
    client._host_keys_filename = None

    with pytest.raises(SSHException, match="revoked"):
        StrictPolicy().missing_host_key(client, "bad.example.com", revoked_key)

    AcceptNewPolicy().missing_host_key(client, "good.example.com", revoked_key)


def test_revoked_key_matches_hashed_hostname(tmp_path):
    revoked_key = RSAKey.generate(1024)
    hashed_hostname = HostKeys.hash_host("revoked.example.com")
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(f"@revoked {hashed_hostname} ssh-rsa {revoked_key.get_base64()}\n")

    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))
    client = SSHClient()
    client._host_keys = host_keys

    with pytest.raises(SSHException, match="revoked"):
        StrictPolicy().missing_host_key(client, "revoked.example.com", revoked_key)


@pytest.mark.parametrize(
    ("marker", "bad_pattern"),
    [
        ("@revoked", "|1|not-valid-base64!|hash"),
        ("@revoked", "|1|AAAA|BBBB"),
        ("@revoked", "!|1|AAAA|BBBB"),
        ("@cert-authority", "|1|AAAA|BBBB"),
    ],
)
def test_malformed_hashed_pattern_on_marker_line_is_skipped(tmp_path, caplog, marker, bad_pattern):
    revoked_key = RSAKey.generate(1024)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text(
        f"{marker} {bad_pattern} ssh-rsa {revoked_key.get_base64()}\n"
        f"@revoked bad.example.com ssh-rsa {revoked_key.get_base64()}\n"
    )

    get_host_keys.cache = {}
    with caplog.at_level(logging.WARNING, logger="pyinfra"):
        host_keys = get_host_keys((str(known_hosts),))

    assert "Skipping bad host keys line" in caplog.text
    assert "invalid hashed host pattern" in caplog.text

    client = SSHClient()
    client._host_keys = host_keys
    with pytest.raises(SSHException, match="revoked"):
        StrictPolicy().missing_host_key(client, "bad.example.com", revoked_key)


def test_revoked_certificate_authority_is_rejected(ssh_ca_keypair, tmp_path):
    known_hosts = tmp_path / "known_hosts"
    ca_key_type, ca_key_data, *_ = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().split()
    known_hosts.write_text(
        f"@cert-authority 192.168.1.* {ca_key_type} {ca_key_data}\n"
        f"@revoked * {ca_key_type} {ca_key_data}\n"
    )

    get_host_keys.cache = {}
    client = SSHClient()
    client._host_keys = get_host_keys((str(known_hosts),))

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))

    with pytest.raises(SSHException, match="revoked"):
        StrictPolicy().missing_host_key(client, "192.168.1.236", server_key)


def test_get_host_keys_missing_file_is_empty(tmp_path):
    get_host_keys.cache = {}
    host_keys = get_host_keys((str(tmp_path / "missing"),))

    assert isinstance(host_keys, PyinfraHostKeys)
    assert host_keys.lookup("example.com") is None


def test_get_host_keys_unreadable_file_raises(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.mkdir()

    get_host_keys.cache = {}
    with pytest.raises(SSHException, match="Failed to read known hosts file"):
        get_host_keys((str(known_hosts),))


def test_get_host_keys_accepts_non_utf8_comment(tmp_path):
    key = RSAKey.generate(1024)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_bytes(f"example.com ssh-rsa {key.get_base64()} comment ".encode() + b"\xe9\n")

    get_host_keys.cache = {}
    assert get_host_keys((str(known_hosts),)).check("example.com", key)


def test_parse_config_known_hosts_files(tmp_path, _clear_ssh_config_cache):
    user_file = tmp_path / "user_known_hosts"
    global_one = tmp_path / "global_known_hosts"
    global_two = tmp_path / "global_known_hosts2"
    config_path = tmp_path / "config"
    config_path.write_text(
        "Host custom\n"
        f"  UserKnownHostsFile {user_file.as_posix()}\n"
        f"  GlobalKnownHostsFile {global_one.as_posix()} {global_two.as_posix()}\n"
        "Host no-files\n"
        "  UserKnownHostsFile none\n"
        "  GlobalKnownHostsFile none\n"
    )

    client = SSHClient()
    parsed = client.parse_config("custom", ssh_config_file=str(config_path))
    assert parsed[4] == (user_file.as_posix(),)
    assert client._global_host_keys_files == (global_one.as_posix(), global_two.as_posix())

    parsed = client.parse_config("no-files", ssh_config_file=str(config_path))
    assert parsed[4] == ()
    assert client._global_host_keys_files == ()


def test_parse_config_honors_strict_host_key_checking(tmp_path, _clear_ssh_config_cache):
    config_path = tmp_path / "config"
    config_path.write_text("Host strict\n  StrictHostKeyChecking yes\n")

    client = SSHClient()
    parsed = client.parse_config("strict", ssh_config_file=str(config_path))
    assert isinstance(parsed[3], StrictPolicy)

    parsed = client.parse_config(
        "strict",
        ssh_config_file=str(config_path),
        strict_host_key_checking="accept-new",
    )
    assert isinstance(parsed[3], AcceptNewPolicy)


def test_parse_config_keeps_key_filename_when_no_real_identityfile(
    tmp_path, _clear_ssh_config_cache
):
    # IdentityFile that doesn't exist on disk must not crash: fall back to the
    # legacy key_filename path and let paramiko handle it.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(tmp_path / "does-not-exist"),
    )

    client = SSHClient()
    _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert "pkey" not in cfg
    assert cfg["key_filename"] == [str(tmp_path / "does-not-exist")]


@patch("pyinfra.connectors.sshuserclient.config.check_call", return_value=0)
def test_fake_invoke_uses_shell(fake):
    with patch.dict(os.environ, {"SHELL": "/bin/dash"}):
        result = FakeInvoke.run("true")
    assert result.ok is True
    fake.assert_called_with(["/bin/dash", "-c", "true"])


@patch("pyinfra.connectors.sshuserclient.config.check_call", return_value=0)
def test_fake_invoke_falls_back_to_bin_sh(fake):
    with patch.dict(os.environ, {}, clear=True):
        result = FakeInvoke.run("true")
    assert result.ok is True
    fake.assert_called_with(["/bin/sh", "-c", "true"])


@patch("pyinfra.connectors.sshuserclient.config.check_call", return_value=0)
def test_match_exec_with_nested_single_quotes(fake):
    config = SSHConfig.from_text(
        "Match exec \"echo '%h' 'lorem ipsum'\"\n    ProxyJump jump-host\n"
    )
    with patch.dict(os.environ, {"SHELL": "/bin/sh"}):
        assert config.lookup("example.com")["proxyjump"] == "jump-host"
    fake.assert_any_call(["/bin/sh", "-c", "echo 'example.com' 'lorem ipsum'"])


def test_paramiko_floor_supports_ssh_client():
    # PKey.from_type_string and pkey.UnknownKeyType were added in paramiko 3.2 (#1290)
    tomllib = pytest.importorskip("tomllib")
    pyproject = tomllib.loads(
        (Path(__file__).parents[2] / "pyproject.toml").read_text(encoding="utf-8"),
    )
    spec = next(
        Requirement(dep)
        for dep in pyproject["project"]["dependencies"]
        if Requirement(dep).name == "paramiko"
    )
    assert not spec.specifier.contains("3.1.0")
    assert spec.specifier.contains("3.2.0")


class _FallbackTransport:
    """Socket-level stand-in for paramiko.Transport, passed to the real
    paramiko.SSHClient.connect through its transport_factory argument."""

    def __init__(self, server_key, start_error=None):
        self.server_key = server_key
        self.start_error = start_error
        self.socks = []
        self.instance = MagicMock(gss_kex_used=False)
        self.instance.get_remote_server_key.return_value = server_key
        if start_error is not None:
            self.instance.start_client.side_effect = start_error

    def __call__(self, sock, **kwargs):
        self.socks.append(sock)
        return self.instance


def _fallback_host_keys(hostname, port, key):
    host_keys = HostKeys()
    host_keys.add(f"[{hostname}]:{port}", key.get_name(), key)
    return host_keys


def _connect_real_paramiko(hostname, transport, **kwargs):
    client = SSHClient()
    client.connect(
        hostname,
        port=2222,
        username="deploy",
        password="secret",
        allow_agent=False,
        look_for_keys=False,
        transport_factory=transport,
        **kwargs,
    )
    return client


@pytest.fixture
def fallback_host_key():
    key = ECDSAKey.generate()
    with (
        patch("pyinfra.connectors.sshuserclient.client.get_ssh_config", return_value=None),
        patch(
            "pyinfra.connectors.sshuserclient.client.get_host_keys",
            return_value=_fallback_host_keys("node.example.lan", 2222, key),
        ),
    ):
        yield key


def test_real_paramiko_fallback_connects_over_ipv4(fallback_host_key):
    transport = _FallbackTransport(fallback_host_key)
    sock = MagicMock()
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror()) as lookup,
        patch("socket.gethostbyname", return_value="192.0.2.21") as resolve,
        patch("socket.create_connection", return_value=sock) as create,
    ):
        _connect_real_paramiko("node.example.lan", transport, timeout=7)

    # Paramiko's own lookup, then the fallback's getaddrinfo retry.
    assert lookup.call_count == 2
    resolve.assert_called_once_with("node.example.lan")
    create.assert_called_once_with(("192.0.2.21", 2222), timeout=7)
    assert transport.socks == [sock]
    transport.instance.start_client.assert_called_once_with(timeout=7)
    transport.instance.auth_password.assert_called_once_with("deploy", "secret")
    sock.close.assert_not_called()


def test_real_paramiko_fallback_tries_next_candidate(fallback_host_key):
    transport = _FallbackTransport(fallback_host_key)
    sock = MagicMock()
    addresses = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::21", 2222, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.21", 2222)),
    ]
    with (
        patch("socket.getaddrinfo", side_effect=[socket.gaierror(), addresses]),
        patch("socket.gethostbyname") as resolve,
        patch("socket.create_connection", side_effect=[OSError("unreachable"), sock]) as create,
    ):
        _connect_real_paramiko("node.example.lan", transport)

    resolve.assert_not_called()
    assert [c.args for c in create.call_args_list] == [
        (("2001:db8::21", 2222),),
        (("192.0.2.21", 2222),),
    ]
    assert transport.socks == [sock]


def test_real_paramiko_fallback_all_candidates_fail(fallback_host_key):
    transport = _FallbackTransport(fallback_host_key)
    last_error = OSError("no route to host")
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror()),
        patch("socket.gethostbyname", return_value="192.0.2.21"),
        patch("socket.create_connection", side_effect=last_error),
    ):
        with pytest.raises(OSError) as raised:
            _connect_real_paramiko("node.example.lan", transport)

    assert raised.value is last_error
    assert transport.socks == []


def test_real_paramiko_fallback_closes_socket_on_handshake_failure(fallback_host_key):
    transport = _FallbackTransport(
        fallback_host_key, start_error=SSHException("Error reading SSH protocol banner")
    )
    sock = MagicMock()
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror()),
        patch("socket.gethostbyname", return_value="192.0.2.21"),
        patch("socket.create_connection", return_value=sock),
    ):
        with pytest.raises(SSHException, match="banner"):
            _connect_real_paramiko("node.example.lan", transport)

    assert transport.socks == [sock]
    sock.close.assert_called_once_with()


def test_real_paramiko_fallback_rejects_mismatched_host_key(fallback_host_key):
    transport = _FallbackTransport(ECDSAKey.generate())
    sock = MagicMock()
    with (
        patch("socket.getaddrinfo", side_effect=socket.gaierror()),
        patch("socket.gethostbyname", return_value="192.0.2.21"),
        patch("socket.create_connection", return_value=sock),
    ):
        with pytest.raises(BadHostKeyException):
            _connect_real_paramiko("node.example.lan", transport)

    transport.instance.auth_password.assert_not_called()
    sock.close.assert_called_once_with()


def test_real_paramiko_explicit_sock_skips_fallback(fallback_host_key):
    transport = _FallbackTransport(fallback_host_key, start_error=socket.gaierror())
    given_sock = MagicMock()
    with (
        patch("socket.getaddrinfo") as lookup,
        patch("socket.gethostbyname") as resolve,
        patch("socket.create_connection") as create,
    ):
        with pytest.raises(socket.gaierror):
            _connect_real_paramiko("node.example.lan", transport, sock=given_sock)

    assert transport.socks == [given_sock]
    lookup.assert_not_called()
    resolve.assert_not_called()
    create.assert_not_called()
    given_sock.close.assert_not_called()


@pytest.mark.skipif(
    sys.platform.startswith("win"),
    reason="Needs a non-blocking pipe to the proxy command",
)
def test_proxy_command_send_writes_past_full_pipe():
    # Under gevent the proxy's stdin is non-blocking, so a single write stops
    # once the pipe is full. send must still deliver every byte (#2146).
    data = b"x" * (1024 * 1024)
    proxy = _ProxyCommand(f"{sys.executable} -c 'import sys; print(len(sys.stdin.buffer.read()))'")
    os.set_blocking(proxy.process.stdin.fileno(), False)

    assert proxy.send(data) == len(data)

    proxy.process.stdin.close()
    assert proxy.process.stdout.read().strip() == str(len(data)).encode()
    proxy.close()
