import os
import socket
import sys
from base64 import b64decode
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, mock_open, patch

import pytest
from packaging.requirements import Requirement
from paramiko import BadHostKeyException, ECDSAKey, HostKeys, PKey, ProxyCommand, SSHException
from paramiko import SSHClient as ParamikoClient
from paramiko.ed25519key import Ed25519Key

from pyinfra.connectors.sshuserclient import SSHClient
from pyinfra.connectors.sshuserclient.client import (
    AskPolicy,
    StrictPolicy,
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
        assert host_keys_file == ("~/.ssh/known_hosts",)  # OpenSSH default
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

        (
            _,
            config,
            forward_agent,
            missing_host_key_policy,
            host_keys_file,
            keep_alive,
            identity_agent,
        ) = client.parse_config("127.0.0.1")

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

        (_, config, _, _, _, _, _) = client.parse_config("any-host")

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

        (_, config, _, _, _, _, _) = client.parse_config("any-host")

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

    @patch(
        "pyinfra.connectors.sshuserclient.client.open",
        mock_open(read_data=SSH_CONFIG_IDENTITY_AGENT),
        create=True,
    )
    def test_load_ssh_config_identity_agent(self):
        """Test that IdentityAgent is parsed from SSH config."""
        client = SSHClient()

        _, config, _, _, _, _, identity_agent = client.parse_config("10.0.0.1")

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

        _, config, _, _, _, _, identity_agent = client.parse_config("10.0.0.2")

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
        _, config, forward_agent, _, _, _, _ = client.parse_config(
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
def _clear_ssh_config_cache(monkeypatch):
    # Prevent disk-key tests from contacting a live developer SSH agent.
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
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


def _make_agent_key(pub_blob: bytes, agent: MagicMock | None = None):
    from paramiko.agent import AgentKey

    return AgentKey(agent or MagicMock(), pub_blob)


def _encrypted_key_pub_blob(ssh_encrypted_key) -> bytes:
    pub_path = Path(f"{ssh_encrypted_key['key']}.pub")
    return b64decode(pub_path.read_text(encoding="utf-8").split()[1])


def test_parse_config_encrypted_identityfile_uses_matching_agent_key_without_prompt(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # Regression for #2066: when ssh-agent already has the encrypted IdentityFile
    # unlocked, parse_config must select that exact AgentKey without prompting.
    other_blob = ECDSAKey.generate().asbytes()
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)

    fake_agent = MagicMock()
    other_key = _make_agent_key(other_blob, fake_agent)
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (other_key, target_key)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent),
        patch("pyinfra.connectors.ssh_util.getpass") as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    fake_getpass.assert_not_called()
    assert cfg["pkey"] is target_key
    assert "key_filename" not in cfg
    # Agent stays open for signing until connect() completes.
    fake_agent.close.assert_not_called()


def test_parse_config_encrypted_identityfile_without_pub_uses_agent_via_openssh_header(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    # Even when <key>.pub is absent, the unencrypted public key blob in the
    # OpenSSH private key header lets us match the agent key without prompting.
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    key_copy = tmp_path / "no_sidecar_key"
    key_copy.write_bytes(ssh_encrypted_key["key"].read_bytes())
    assert not Path(f"{key_copy}.pub").exists()

    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(config_path, host="myhost", IdentityFile=str(key_copy))

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent),
        patch("pyinfra.connectors.ssh_util.getpass") as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    fake_getpass.assert_not_called()
    assert cfg["pkey"] is target_key
    assert "key_filename" not in cfg


def test_parse_config_pub_identityfile_uses_matching_agent_key(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    pub_file = Path(f"{ssh_encrypted_key['key']}.pub")

    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(config_path, host="myhost", IdentityFile=str(pub_file))

    client = SSHClient()
    with patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert cfg["pkey"] is target_key
    assert "key_filename" not in cfg


def test_parse_config_agent_key_attaches_adjacent_certificate(
    ssh_ca_keypair, tmp_path, _clear_ssh_config_cache
):
    pub_blob = Ed25519Key(filename=str(ssh_ca_keypair["user_key"])).asbytes()
    fake_agent = MagicMock()
    agent_key = _make_agent_key(pub_blob, fake_agent)
    fake_agent.get_keys.return_value = (agent_key,)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_ca_keypair["user_key"]),
    )

    client = SSHClient()
    with patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert cfg["pkey"] is agent_key
    assert agent_key.public_blob is not None
    assert agent_key.public_blob.key_type == CERT_KEY_TYPE


def test_parse_config_respects_allow_agent_false_and_identityagent_none(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    fake_agent = MagicMock()
    fake_agent.get_keys.return_value = (_make_agent_key(target_blob, fake_agent),)

    # 1. allow_agent=False skips the agent and prompts for passphrase in CLI mode.
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )
    client = SSHClient()
    with (
        patch(
            "pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent
        ) as agent_cls,
        patch(
            "pyinfra.connectors.ssh_util.getpass",
            return_value=ssh_encrypted_key["passphrase"],
        ) as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config(
            "myhost",
            {"allow_agent": False},
            ssh_config_file=str(config_path),
        )
    agent_cls.assert_not_called()
    fake_getpass.assert_called_once()
    assert isinstance(cfg["pkey"], PKey)

    # 2. IdentityAgent none in ssh_config also skips the agent.
    config_none = tmp_path / "ssh_config_none"
    _write_ssh_config(
        config_none,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
        IdentityAgent="none",
    )
    with (
        patch(
            "pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent
        ) as agent_cls,
        patch(
            "pyinfra.connectors.ssh_util.getpass",
            return_value=ssh_encrypted_key["passphrase"],
        ) as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_none))
    agent_cls.assert_not_called()
    fake_getpass.assert_called_once()
    assert isinstance(cfg["pkey"], PKey)


def test_parse_config_identityagent_socket_used_and_restored_for_lookup(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    seen_socks: list[str | None] = []
    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    def _agent_factory():
        seen_socks.append(os.environ.get("SSH_AUTH_SOCK"))
        return fake_agent

    custom_sock = str(tmp_path / "custom-agent.sock")
    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
        IdentityAgent=custom_sock,
    )

    client = SSHClient()
    with (
        patch.dict(os.environ, {"SSH_AUTH_SOCK": "/orig/agent.sock"}),
        patch("pyinfra.connectors.sshuserclient.client.Agent", side_effect=_agent_factory),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))
        assert os.environ.get("SSH_AUTH_SOCK") == "/orig/agent.sock"

    assert seen_socks == [custom_sock]
    assert cfg["pkey"] is target_key


def test_parse_config_unmatched_agent_closes_agent_and_falls_back_to_disk(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    other_blob = ECDSAKey.generate().asbytes()
    fake_agent = MagicMock()
    fake_agent.get_keys.return_value = (_make_agent_key(other_blob, fake_agent),)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent),
        patch(
            "pyinfra.connectors.ssh_util.getpass",
            return_value=ssh_encrypted_key["passphrase"],
        ) as fake_getpass,
        patch("pyinfra.is_cli", True),
    ):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    fake_agent.close.assert_called_once()
    fake_getpass.assert_called_once()
    assert isinstance(cfg["pkey"], PKey)


def test_connect_closes_identity_agent_connection_after_handshake(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent),
        patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect") as mock_connect,
    ):
        client.connect("myhost", _pyinfra_ssh_config_file=str(config_path))

    assert mock_connect.call_args.kwargs["pkey"] is target_key
    fake_agent.close.assert_called_once()


def test_parse_config_agent_key_ignores_malformed_and_incompatible_certificates(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    ecdsa_key = ECDSAKey.generate()
    incompatible_cert = tmp_path / "incompatible-cert.pub"
    incompatible_cert.write_text(
        f"{ecdsa_key.get_name()} {ecdsa_key.get_base64()} wrong-type\n",
        encoding="utf-8",
    )

    bad_b64_cert = tmp_path / "bad-b64-cert.pub"
    bad_b64_cert.write_text(
        f"{CERT_KEY_TYPE} !!!not-base64!!!\n",
        encoding="utf-8",
    )

    malformed_cert = tmp_path / "malformed-cert.pub"
    malformed_cert.write_text("not-enough-fields\n", encoding="utf-8")

    for idx, cert_path in enumerate((malformed_cert, bad_b64_cert, incompatible_cert)):
        fake_agent = MagicMock()
        target_key = _make_agent_key(target_blob, fake_agent)
        fake_agent.get_keys.return_value = (target_key,)

        config_path = tmp_path / f"ssh_config_bad_cert_{idx}"
        _write_ssh_config(
            config_path,
            host="myhost",
            IdentityFile=str(ssh_encrypted_key["key"]),
            CertificateFile=str(cert_path),
        )

        client = SSHClient()
        with patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent):
            _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

        assert cfg["pkey"] is target_key
        assert target_key.public_blob is None
        assert "key_filename" not in cfg


def test_parse_config_agent_key_ignores_malformed_implicit_certificate(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    key_copy = tmp_path / "agent_bad_implicit_key"
    key_copy.write_bytes(ssh_encrypted_key["key"].read_bytes())
    (tmp_path / "agent_bad_implicit_key-cert.pub").write_bytes(b"\xff\xfe\x00\x01")

    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config_bad_implicit"
    _write_ssh_config(config_path, host="myhost", IdentityFile=str(key_copy))

    client = SSHClient()
    with patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert cfg["pkey"] is target_key
    assert target_key.public_blob is None
    assert "key_filename" not in cfg


def test_parse_config_disk_identity_ignores_malformed_and_incompatible_certificates(
    ssh_ca_keypair, tmp_path, _clear_ssh_config_cache
):
    # Unencrypted key on disk with a malformed or incompatible cert must not
    # abort parse_config with an unhandled ValueError.
    bare_key = tmp_path / "disk_ed25519"
    bare_key.write_bytes(ssh_ca_keypair["user_key"].read_bytes())
    (tmp_path / "disk_ed25519-cert.pub").write_text("malformed-cert\n", encoding="utf-8")

    config_implicit = tmp_path / "ssh_config_disk_bad_implicit"
    _write_ssh_config(config_implicit, host="myhost", IdentityFile=str(bare_key))

    client = SSHClient()
    _, cfg, *_ = client.parse_config(
        "myhost",
        {"allow_agent": False},
        ssh_config_file=str(config_implicit),
    )
    assert "pkey" not in cfg
    assert cfg["key_filename"] == [str(bare_key)]

    ecdsa_key = ECDSAKey.generate()
    incompatible_cert = tmp_path / "disk_incompatible-cert.pub"
    incompatible_cert.write_text(
        f"{ecdsa_key.get_name()} {ecdsa_key.get_base64()} wrong-type\n",
        encoding="utf-8",
    )
    config_explicit = tmp_path / "ssh_config_disk_incompat"
    _write_ssh_config(
        config_explicit,
        host="myhost",
        IdentityFile=str(bare_key),
        CertificateFile=str(incompatible_cert),
    )

    _, cfg, *_ = client.parse_config(
        "myhost",
        {"allow_agent": False},
        ssh_config_file=str(config_explicit),
    )
    assert "pkey" not in cfg
    assert cfg["key_filename"] == [str(bare_key)]


def test_parse_config_truncated_openssh_key_skips_agent_lookup(tmp_path, _clear_ssh_config_cache):
    from base64 import b64encode

    from paramiko.message import Message

    msg = Message()
    msg.add_string("none")
    msg.add_string("none")
    msg.add_string("")
    msg.add_int(1)
    # Truncated before the public key blob string.
    raw = b"openssh-key-v1\x00" + msg.asbytes()
    trunc_key = tmp_path / "truncated_openssh_key"
    trunc_key.write_text(
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        + b64encode(raw).decode("ascii")
        + "\n-----END OPENSSH PRIVATE KEY-----\n",
        encoding="utf-8",
    )

    config_path = tmp_path / "ssh_config_trunc"
    _write_ssh_config(config_path, host="myhost", IdentityFile=str(trunc_key))

    client = SSHClient()
    with patch("pyinfra.connectors.sshuserclient.client.Agent") as agent_cls:
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    agent_cls.assert_not_called()
    assert "pkey" not in cfg
    assert cfg["key_filename"] == [str(trunc_key)]


def test_parse_config_does_not_leak_identity_agent_conn_if_proxyjump_fails(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config_proxyjump_fail"
    config_path.write_text(
        f"Host bastion\n"
        f"    HostName 127.0.0.1\n"
        f"Host myhost\n"
        f"    IdentityFile {ssh_encrypted_key['key']}\n"
        f"    ProxyJump bastion\n",
        encoding="utf-8",
    )

    client = SSHClient()
    with (
        patch(
            "pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent
        ) as agent_cls,
        patch.object(SSHClient, "connect", side_effect=SSHException("bastion unreachable")),
    ):
        with pytest.raises(SSHException, match="bastion unreachable"):
            client.parse_config("myhost", ssh_config_file=str(config_path))

    agent_cls.assert_not_called()
    assert client._identity_agent_conn is None


def test_connect_closes_identity_agent_connection_on_handshake_error(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    fake_agent = MagicMock()
    target_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (target_key,)

    config_path = tmp_path / "ssh_config_connect_error"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with (
        patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent),
        patch(
            "pyinfra.connectors.sshuserclient.client.ParamikoClient.connect",
            side_effect=SSHException("handshake failed"),
        ),
    ):
        with pytest.raises(SSHException, match="handshake failed"):
            client.connect("myhost", _pyinfra_ssh_config_file=str(config_path))

    fake_agent.close.assert_called_once()
    assert client._identity_agent_conn is None


def test_find_matching_agent_key_prefers_exact_blob_match(
    ssh_encrypted_key, tmp_path, _clear_ssh_config_cache
):
    target_blob = _encrypted_key_pub_blob(ssh_encrypted_key)
    fake_agent = MagicMock()
    # Simulate a cert-wrapped AgentKey whose asbytes() equals target_blob but
    # whose wire blob differs, listed before the plain key with exact blob match.
    cert_like_key = MagicMock()
    cert_like_key.blob = b"cert-wire-blob"
    cert_like_key.asbytes.return_value = target_blob
    plain_key = _make_agent_key(target_blob, fake_agent)
    fake_agent.get_keys.return_value = (cert_like_key, plain_key)

    config_path = tmp_path / "ssh_config_exact_blob"
    _write_ssh_config(
        config_path,
        host="myhost",
        IdentityFile=str(ssh_encrypted_key["key"]),
    )

    client = SSHClient()
    with patch("pyinfra.connectors.sshuserclient.client.Agent", return_value=fake_agent):
        _, cfg, *_ = client.parse_config("myhost", ssh_config_file=str(config_path))

    assert cfg["pkey"] is plain_key
    client.close()
    fake_agent.close.assert_called_once()
    assert client._identity_agent_conn is None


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
