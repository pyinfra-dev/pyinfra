import importlib
from io import BytesIO
from pathlib import Path
from socket import error as socket_error, gaierror
from tempfile import TemporaryDirectory
from unittest import TestCase, mock, skipUnless

import paramiko
import pytest
from paramiko import AuthenticationException, PasswordRequiredException, SSHException
from paramiko.auth_handler import AuthHandler

import pyinfra
from pyinfra.api import Config, Host, HiddenValue, State, StringCommand
from pyinfra.api.connect import connect_all
from pyinfra.api.exceptions import ConnectError, PyinfraError
from pyinfra.connectors import ssh
from pyinfra.connectors.ssh_util import (
    _patch_paramiko_dss_key_value_error,
    _patch_paramiko_sk_key_support,
)
from pyinfra.connectors.sshuserclient.client import (
    SSHClient as SSHUserClient,
    AcceptNewPolicy,
    AskPolicy,
    HostKeyAliasHostKeys,
    HostKeyAliasPolicy,
    StrictPolicy,
    _add_cert_authority,
    _copy_new_host_keys,
    get_host_keys,
    get_ssh_config,
)
from pyinfra.connectors.util import CommandOutput
from pyinfra.context import ctx_state

from ..util import make_inventory

# DSA support was removed in paramiko 4, where the DSSKey patch is a no-op.
DSSKey = getattr(paramiko, "DSSKey", None)


def make_raise_exception_function(cls, *args, **kwargs):
    def handler(*a, **kw):
        raise cls(*args, **kwargs)

    return handler


# Matches Paramiko's pre-paramiko/paramiko#2475 helper shape.
def buggy_get_key_type_and_bits(self, key):
    if key.public_blob:
        return key.public_blob.key_type, key.public_blob.key_blob
    return key.get_name(), key


def self_touching_get_key_type_and_bits(self, key):
    if self is None:
        raise RuntimeError("self is required")
    return key.get_name(), key


class FakeSkKey:
    @property
    def public_blob(self):
        raise AttributeError("public_blob")

    def get_name(self):
        return "sk-ssh-ed25519@openssh.com"


class FakePublicBlob:
    key_type = "ssh-ed25519-cert-v01@openssh.com"
    key_blob = b"public-key-blob"


class FakeBlobKey:
    def __init__(self, public_blob):
        self.public_blob = public_blob

    def get_name(self):
        return "ssh-ed25519"


# Matches the ``cryptography`` rejection paramiko/paramiko#1839 lets escape.
def value_error_sign_ssh_data(self, data, algorithm=None):
    raise ValueError("q must be exactly 160, 224, or 256 bits long")


def working_sign_ssh_data(self, data, algorithm=None):
    return f"signed:{data!r}"


class TestParamikoSkKeyPatch(TestCase):
    def test_patch_paramiko_sk_key_support_handles_missing_public_blob(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            _patch_paramiko_sk_key_support()

            key = FakeSkKey()
            self.assertEqual(
                AuthHandler._get_key_type_and_bits(None, key),
                (key.get_name(), key),
            )
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    def test_patch_paramiko_sk_key_support_preserves_public_blob(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            _patch_paramiko_sk_key_support()

            public_blob = FakePublicBlob()
            self.assertEqual(
                AuthHandler._get_key_type_and_bits(None, FakeBlobKey(public_blob)),
                (public_blob.key_type, public_blob.key_blob),
            )
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    def test_patch_paramiko_sk_key_support_is_idempotent(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            _patch_paramiko_sk_key_support()
            patched_method = AuthHandler._get_key_type_and_bits

            _patch_paramiko_sk_key_support()

            self.assertIs(AuthHandler._get_key_type_and_bits, patched_method)
            self.assertTrue(getattr(patched_method, "_pyinfra_sk_patch", False))
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    def test_patch_paramiko_sk_key_support_does_not_probe_current_method(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = self_touching_get_key_type_and_bits

            _patch_paramiko_sk_key_support()

            key = FakeSkKey()
            self.assertEqual(
                AuthHandler._get_key_type_and_bits(None, key),
                (key.get_name(), key),
            )
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    def test_patch_paramiko_sk_key_support_ignores_missing_paramiko_method(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = None

            _patch_paramiko_sk_key_support()

            self.assertIsNone(AuthHandler._get_key_type_and_bits)
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    def test_importing_ssh_and_building_inventory_does_not_patch_paramiko_sk_key_support(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            importlib.reload(ssh)
            make_inventory()

            self.assertIs(AuthHandler._get_key_type_and_bits, buggy_get_key_type_and_bits)
        finally:
            AuthHandler._get_key_type_and_bits = original_method
            importlib.reload(ssh)

    def test_sshuserclient_connect_patches_paramiko_sk_key_support(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            client = SSHUserClient()
            with (
                mock.patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect"),
                mock.patch("pyinfra.connectors.sshuserclient.client.get_host_keys"),
                mock.patch(
                    "pyinfra.connectors.sshuserclient.client.get_ssh_config",
                    return_value=None,
                ),
            ):
                client.connect("somehost", allow_agent=False, look_for_keys=False)

            key = FakeSkKey()
            self.assertEqual(
                AuthHandler._get_key_type_and_bits(None, key),
                (key.get_name(), key),
            )
        finally:
            AuthHandler._get_key_type_and_bits = original_method


@skipUnless(DSSKey is not None, "paramiko no longer ships DSSKey (paramiko 4+)")
class TestParamikoDssKeyPatch(TestCase):
    def test_patch_paramiko_dss_key_value_error_reraises_as_ssh_exception(self):
        original_method = DSSKey.sign_ssh_data
        try:
            DSSKey.sign_ssh_data = value_error_sign_ssh_data

            _patch_paramiko_dss_key_value_error()

            with self.assertRaises(SSHException) as raised:
                DSSKey.sign_ssh_data(mock.Mock(), b"blob")
            self.assertEqual(
                str(raised.exception),
                "q must be exactly 160, 224, or 256 bits long",
            )
        finally:
            DSSKey.sign_ssh_data = original_method

    def test_patch_paramiko_dss_key_value_error_passes_through_valid_key(self):
        original_method = DSSKey.sign_ssh_data
        try:
            DSSKey.sign_ssh_data = working_sign_ssh_data

            _patch_paramiko_dss_key_value_error()

            self.assertEqual(
                DSSKey.sign_ssh_data(mock.Mock(), b"blob"),
                "signed:b'blob'",
            )
        finally:
            DSSKey.sign_ssh_data = original_method

    def test_patch_paramiko_dss_key_value_error_is_idempotent(self):
        original_method = DSSKey.sign_ssh_data
        try:
            DSSKey.sign_ssh_data = value_error_sign_ssh_data

            _patch_paramiko_dss_key_value_error()
            patched_method = DSSKey.sign_ssh_data

            _patch_paramiko_dss_key_value_error()

            self.assertIs(DSSKey.sign_ssh_data, patched_method)
            self.assertTrue(getattr(patched_method, "_pyinfra_dss_patch", False))
        finally:
            DSSKey.sign_ssh_data = original_method

    def test_patch_paramiko_dss_key_value_error_noop_without_dss_key(self):
        original_method = DSSKey.sign_ssh_data

        with mock.patch("paramiko.DSSKey", None):
            _patch_paramiko_dss_key_value_error()

        self.assertIs(DSSKey.sign_ssh_data, original_method)

    def test_sshuserclient_connect_patches_paramiko_dss_key_value_error(self):
        original_method = DSSKey.sign_ssh_data
        try:
            DSSKey.sign_ssh_data = value_error_sign_ssh_data

            client = SSHUserClient()
            with (
                mock.patch("pyinfra.connectors.sshuserclient.client.ParamikoClient.connect"),
                mock.patch("pyinfra.connectors.sshuserclient.client.get_host_keys"),
                mock.patch(
                    "pyinfra.connectors.sshuserclient.client.get_ssh_config",
                    return_value=None,
                ),
            ):
                client.connect("somehost", allow_agent=False, look_for_keys=False)

            with self.assertRaises(SSHException):
                DSSKey.sign_ssh_data(mock.Mock(), b"blob")
        finally:
            DSSKey.sign_ssh_data = original_method


class TestSSHConnector(TestCase):
    def setUp(self):
        self.fake_connect_patch = mock.patch("pyinfra.connectors.ssh.SSHClient.connect")
        self.fake_connect_mock = self.fake_connect_patch.start()
        # The memoized get_file_transfer_connection keys its cache on
        # str(connector), which includes the memory address: a recycled address
        # leaks a dead mock from a previous test
        # (https://github.com/pyinfra-dev/pyinfra/issues/1387).
        ssh.SSHConnector.get_file_transfer_connection.cache.clear()

    def tearDown(self):
        self.fake_connect_patch.stop()

    def test_connect_all(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        connect_all(state)
        assert len(state.active_hosts) == 2

    def test_connect_host(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect(reason=True)
        assert len(state.active_hosts) == 0

    def test_connect_patches_paramiko_sk_key_support(self):
        original_method = AuthHandler._get_key_type_and_bits
        try:
            AuthHandler._get_key_type_and_bits = buggy_get_key_type_and_bits

            inventory = make_inventory(hosts=("somehost",))
            state = State(inventory, Config())
            connect_all(state)

            key = FakeSkKey()
            self.assertEqual(
                AuthHandler._get_key_type_and_bits(None, key),
                (key.get_name(), key),
            )
        finally:
            AuthHandler._get_key_type_and_bits = original_method

    @skipUnless(DSSKey is not None, "paramiko no longer ships DSSKey (paramiko 4+)")
    def test_connect_patches_paramiko_dss_key_value_error(self):
        original_method = DSSKey.sign_ssh_data
        try:
            DSSKey.sign_ssh_data = value_error_sign_ssh_data

            inventory = make_inventory(hosts=("somehost",))
            state = State(inventory, Config())
            connect_all(state)

            with self.assertRaises(SSHException):
                DSSKey.sign_ssh_data(mock.Mock(), b"blob")
        finally:
            DSSKey.sign_ssh_data = original_method

    def test_connect_all_password(self):
        inventory = make_inventory(override_data={"ssh_password": "test"})

        # Get a host
        somehost = inventory.get_host("somehost")
        assert somehost.data.ssh_password == "test"

        state = State(inventory, Config())
        connect_all(state)

        assert len(state.active_hosts) == 2

    @mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True)
    @mock.patch("pyinfra.connectors.ssh_util.RSAKey.from_private_key_file")
    def test_connect_exceptions(self, fake_key_open):
        for exception_class in (
            AuthenticationException,
            SSHException,
            gaierror,
            socket_error,
            EOFError,
        ):
            state = State(make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)), Config())

            self.fake_connect_mock.side_effect = make_raise_exception_function(exception_class)

            with self.assertRaises(PyinfraError):
                connect_all(state)

            assert len(state.active_hosts) == 0

    # SSH key tests
    #

    def test_connect_with_rsa_ssh_key(self):
        state = State(make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)), Config())

        with (
            mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True),
            mock.patch(
                "pyinfra.connectors.ssh_util.RSAKey.from_private_key_file",
            ) as fake_key_open,
        ):
            fake_key = mock.MagicMock()
            fake_key_open.return_value = fake_key

            connect_all(state)

            # Check the key was created properly
            fake_key_open.assert_called_with(filename="testkey")
            # Check the certificate file was then loaded
            fake_key.load_certificate.assert_called_with("testkey-cert.pub")

            # And check the Paramiko SSH call was correct
            self.fake_connect_mock.assert_called_with(
                "somehost",
                allow_agent=False,
                look_for_keys=False,
                pkey=fake_key,
                timeout=10,
                username="vagrant",
                _pyinfra_ssh_forward_agent=False,
                _pyinfra_ssh_config_file=None,
                _pyinfra_ssh_known_hosts_file=None,
                _pyinfra_ssh_strict_host_key_checking="accept-new",
                _pyinfra_ssh_paramiko_connect_kwargs=None,
            )

        # Check that loading the same key again is cached in the state
        second_state = State(
            make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)),
            Config(),
        )
        second_state.private_keys = state.private_keys

        connect_all(second_state)

    def test_retry_paramiko_agent_keys_single_key(self):
        connector = ssh.SSHConnector.__new__(ssh.SSHConnector)
        connector.client = mock.Mock()

        attempts = []
        connect_outcomes = [None]

        def make_client():
            client = mock.Mock()

            def fake_connect(hostname, **kwargs):
                attempts.append(dict(kwargs))
                outcome = connect_outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome

            client.connect.side_effect = fake_connect
            client.close = mock.Mock()
            return client

        with (
            mock.patch("pyinfra.connectors.ssh.Agent") as fake_agent,
            mock.patch("pyinfra.connectors.ssh.SSHClient", side_effect=make_client),
        ):
            fake_agent.return_value.get_keys.return_value = ["key-one"]

            result = connector._retry_paramiko_agent_keys(
                "host",
                {"allow_agent": True},
                SSHException("No existing session"),
            )

        self.assertTrue(result)
        self.assertEqual(
            attempts,
            [
                {"allow_agent": False, "pkey": "key-one"},
            ],
        )

    def test_retry_paramiko_agent_keys_returns_false_without_keys(self):
        connector = ssh.SSHConnector.__new__(ssh.SSHConnector)
        connector.client = mock.Mock()

        with mock.patch("pyinfra.connectors.ssh.Agent") as fake_agent:
            fake_agent.return_value.get_keys.return_value = []

            result = connector._retry_paramiko_agent_keys(
                "host",
                {"allow_agent": True},
                SSHException("No existing session"),
            )

        self.assertFalse(result)

    @mock.patch("pyinfra.connectors.ssh.Agent")
    def test_connect_retries_agent_keys_after_paramiko_failure(self, fake_agent):
        key_one = mock.Mock(name="agent-key-1")
        key_two = mock.Mock(name="agent-key-2")
        fake_agent.return_value.get_keys.return_value = [key_one, key_two]

        connect_calls = []

        def fake_connect(hostname, **kwargs):
            connect_calls.append((hostname, dict(kwargs)))
            if len(connect_calls) == 1:
                raise SSHException("No existing session")

        self.fake_connect_mock.side_effect = fake_connect

        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())

        connect_all(state)

        self.assertEqual(len(state.active_hosts), 1)
        self.assertEqual(len(connect_calls), 2)

        first_hostname, first_kwargs = connect_calls[0]
        self.assertEqual(first_hostname, "somehost")
        self.assertTrue(first_kwargs.get("allow_agent"))
        self.assertNotIn("pkey", first_kwargs)

        second_hostname, second_kwargs = connect_calls[1]
        self.assertEqual(second_hostname, "somehost")
        self.assertFalse(second_kwargs.get("allow_agent"))
        self.assertIs(second_kwargs.get("pkey"), key_two)

    def test_connect_with_rsa_ssh_key_password(self):
        state = State(
            make_inventory(
                hosts=(
                    (
                        "somehost",
                        {"ssh_key": "testkey", "ssh_key_password": "testpass"},
                    ),
                ),
            ),
            Config(),
        )

        with (
            mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True),
            mock.patch(
                "pyinfra.connectors.ssh_util.RSAKey.from_private_key_file",
            ) as fake_key_open,
        ):
            fake_key = mock.MagicMock()

            def fake_key_open_fail(*args, **kwargs):
                if "password" not in kwargs:
                    raise PasswordRequiredException()
                return fake_key

            fake_key_open.side_effect = fake_key_open_fail

            connect_all(state)

            # Check the key was created properly
            fake_key_open.assert_called_with(filename="testkey", password="testpass")
            # Check the certificate file was then loaded
            fake_key.load_certificate.assert_called_with("testkey-cert.pub")

    def test_connect_with_rsa_ssh_key_password_from_prompt(self):
        state = State(make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)), Config())

        with (
            mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True),
            mock.patch(
                "pyinfra.connectors.ssh_util.getpass",
                lambda *args, **kwargs: "testpass",
            ),
            mock.patch(
                "pyinfra.connectors.ssh_util.RSAKey.from_private_key_file",
            ) as fake_key_open,
        ):
            fake_key = mock.MagicMock()

            def fake_key_open_fail(*args, **kwargs):
                if "password" not in kwargs:
                    raise PasswordRequiredException()
                return fake_key

            fake_key_open.side_effect = fake_key_open_fail

            pyinfra.is_cli = True
            connect_all(state)
            pyinfra.is_cli = False

            # Check the key was created properly
            fake_key_open.assert_called_with(filename="testkey", password="testpass")
            # Check the certificate file was then loaded
            fake_key.load_certificate.assert_called_with("testkey-cert.pub")

    def test_connect_with_rsa_ssh_key_missing_password(self):
        state = State(make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)), Config())

        with (
            mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True),
            mock.patch(
                "pyinfra.connectors.ssh_util.RSAKey.from_private_key_file",
            ) as fake_key_open,
        ):
            fake_key_open.side_effect = make_raise_exception_function(PasswordRequiredException)

            fake_key = mock.MagicMock()
            fake_key_open.return_value = fake_key

            with self.assertRaises(PyinfraError) as e:
                connect_all(state)

            assert e.exception.args[0] == (
                "Private key file (testkey) is encrypted, set ssh_key_password to use this key"
            )

    def test_connect_with_rsa_ssh_key_wrong_password(self):
        state = State(
            make_inventory(
                hosts=(
                    (
                        "somehost",
                        {"ssh_key": "testkey", "ssh_key_password": "testpass"},
                    ),
                ),
            ),
            Config(),
        )

        fake_fail_from_private_key_file = mock.MagicMock()
        fake_fail_from_private_key_file.side_effect = make_raise_exception_function(SSHException)

        with (
            mock.patch("pyinfra.connectors.ssh_util.Path.is_file", lambda *args, **kwargs: True),
            mock.patch(
                "pyinfra.connectors.ssh_util.ECDSAKey.from_private_key_file",
                fake_fail_from_private_key_file,
            ),
            mock.patch(
                "pyinfra.connectors.ssh_util.Ed25519Key.from_private_key_file",
                fake_fail_from_private_key_file,
            ),
            mock.patch(
                "pyinfra.connectors.ssh_util.RSAKey.from_private_key_file",
            ) as fake_key_open,
        ):

            def fake_key_open_fail(*args, **kwargs):
                if "password" not in kwargs:
                    raise PasswordRequiredException
                raise SSHException

            fake_key_open.side_effect = fake_key_open_fail

            fake_key = mock.MagicMock()
            fake_key_open.return_value = fake_key

            with self.assertRaises(PyinfraError) as e:
                connect_all(state)

            assert e.exception.args[0] == "Invalid private key file: testkey"

        assert fake_fail_from_private_key_file.call_count == 2

    def test_connect_with_missing_ssh_key(self):
        state = State(make_inventory(hosts=(("somehost", {"ssh_key": "testkey"}),)), Config())

        with self.assertRaises(PyinfraError) as e:
            connect_all(state)

        self.assertTrue(e.exception.args[0].startswith("No such private key file:"))

    # SSH command tests
    #

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdin = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = fake_stdin, fake_stdout, mock.MagicMock()

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        command = "echo Šablony"
        fake_stdout.channel.recv_exit_status.return_value = 0

        out = host.run_shell_command(command, _stdin="hello", print_output=True)
        assert len(out) == 2

        status, output = out
        assert status is True
        fake_stdin.write.assert_called_with(b"hello\n")

        combined_out = host.run_shell_command(
            command,
            _stdin="hello",
            print_output=True,
        )
        assert len(combined_out) == 2

        fake_ssh.exec_command.assert_called_with("sh -c 'echo Šablony'", get_pty=False)

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_binary_stdin(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdin = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = fake_stdin, fake_stdout, mock.MagicMock()

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        fake_stdout.channel.recv_exit_status.return_value = 0

        payload = b"\x00binary\xffwith\nnewlines\n\x1b"
        status, _ = host.run_shell_command("cat > /dest", _stdin=BytesIO(payload))
        assert status is True
        fake_stdin.write.assert_called_with(payload)

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_binary_stdout(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = (
            mock.MagicMock(),
            fake_stdout,
            mock.MagicMock(),
        )

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        fake_stdout.channel.recv_exit_status.return_value = 0
        payload = b"\x00binary\xffwith\nnewlines\n\x1b"
        fake_stdout.read.side_effect = [payload, b""]

        sink = BytesIO()
        status, output = host.run_shell_command("cat /src", _stdout=sink)

        assert status is True
        assert sink.getvalue() == payload
        assert output.stdout_lines == []

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_stdout_sink_with_pty_raises(self, fake_ssh_client):
        fake_ssh_client.return_value = mock.MagicMock()

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        # A pseudoTTY merges stderr into stdout, so the sink would capture error output and
        # prompts instead of the command's own output.
        with self.assertRaises(PyinfraError):
            host.run_shell_command("cat /src", _stdout=BytesIO(), _get_pty=True)

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_pty_without_sink_still_works(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = mock.MagicMock(), fake_stdout, mock.MagicMock()
        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        fake_stdout.channel.recv_exit_status.return_value = 0
        status, _ = host.run_shell_command("echo hi", _get_pty=True)

        assert status is True
        fake_ssh.exec_command.assert_called_with("sh -c 'echo hi'", get_pty=True)

    @mock.patch("pyinfra.connectors.util.getpass")
    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_sudo_retry_rewinds_stdin_and_sink(
        self,
        fake_ssh_client,
        fake_getpass,
    ):
        fake_ssh = mock.MagicMock()
        (
            first_stdin,
            probe_stdin,
            second_stdin,
            third_stdin,
        ) = (mock.MagicMock() for _ in range(4))
        (
            first_stdout,
            probe_stdout,
            second_stdout,
            third_stdout,
        ) = (mock.MagicMock() for _ in range(4))
        (
            first_stderr,
            probe_stderr,
            second_stderr,
            third_stderr,
        ) = (mock.MagicMock() for _ in range(4))

        # The prompt can only reach the sudo detection through stderr here, because stdout
        # is diverted into the sink.
        first_stderr.__iter__.return_value = ["sudo: a password is required\r"]
        probe_stdout.__iter__.return_value = ["sudo: a password is required"]
        second_stdout.__iter__.return_value = ["/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"]

        # Both the first attempt and the retried command write into the sink.
        first_stdout.read.side_effect = [b"attempt-1", b""]
        third_stdout.read.side_effect = [b"attempt-2", b""]

        fake_ssh.exec_command.side_effect = [
            (first_stdin, first_stdout, first_stderr),
            (probe_stdin, probe_stdout, probe_stderr),
            (second_stdin, second_stdout, second_stderr),
            (third_stdin, third_stdout, third_stderr),
        ]
        fake_ssh_client.return_value = fake_ssh
        fake_getpass.return_value = "password"

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        first_stdout.channel.recv_exit_status.return_value = 1
        probe_stdout.channel.recv_exit_status.return_value = 0
        second_stdout.channel.recv_exit_status.return_value = 0
        third_stdout.channel.recv_exit_status.return_value = 0

        payload = b"\x00binary\xffpayload"
        stdin = BytesIO(b"header" + payload)
        stdin.seek(len(b"header"))
        sink = BytesIO(b"prefix")
        sink.seek(len(b"prefix"))
        status, _ = host.run_shell_command(
            "cat > /dest",
            _sudo=True,
            _stdin=stdin,
            _stdout=sink,
        )

        assert status is True

        # The retried command must send the same payload, not the exhausted stream.
        first_stdin.write.assert_called_with(payload)
        third_stdin.write.assert_called_with(payload)

        # The retry must replace the first attempt's output, keeping the prefix.
        assert sink.getvalue() == b"prefixattempt-2"

    @mock.patch("pyinfra.connectors.util.getpass")
    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_sudo_retry_buffers_a_generator_stdin(
        self,
        fake_ssh_client,
        fake_getpass,
    ):
        fake_ssh = mock.MagicMock()
        (
            first_stdin,
            probe_stdin,
            second_stdin,
            third_stdin,
        ) = (mock.MagicMock() for _ in range(4))
        (
            first_stdout,
            probe_stdout,
            second_stdout,
            third_stdout,
        ) = (mock.MagicMock() for _ in range(4))
        (
            first_stderr,
            probe_stderr,
            second_stderr,
            third_stderr,
        ) = (mock.MagicMock() for _ in range(4))

        first_stderr.__iter__.return_value = ["sudo: a password is required\r"]
        probe_stdout.__iter__.return_value = ["sudo: a password is required"]
        second_stdout.__iter__.return_value = ["/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"]
        third_stderr.__iter__.return_value = []

        fake_ssh.exec_command.side_effect = [
            (first_stdin, first_stdout, first_stderr),
            (probe_stdin, probe_stdout, probe_stderr),
            (second_stdin, second_stdout, second_stderr),
            (third_stdin, third_stdout, third_stderr),
        ]
        fake_ssh_client.return_value = fake_ssh
        fake_getpass.return_value = "password"

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        first_stdout.channel.recv_exit_status.return_value = 1
        probe_stdout.channel.recv_exit_status.return_value = 0
        second_stdout.channel.recv_exit_status.return_value = 0
        third_stdout.channel.recv_exit_status.return_value = 0

        status, _ = host.run_shell_command(
            "cat > /dest",
            _sudo=True,
            _stdin=(line for line in ["header", "payload"]),
        )

        assert status is True
        expected_calls = [mock.call(b"header\n"), mock.call(b"payload\n")]
        first_stdin.write.assert_has_calls(expected_calls)
        third_stdin.write.assert_has_calls(expected_calls)

    @mock.patch("pyinfra.api.output._echo")
    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_masked(self, fake_ssh_client, fake_echo):
        fake_ssh = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = (
            mock.MagicMock(),
            fake_stdout,
            mock.MagicMock(),
        )

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        command = StringCommand("echo", HiddenValue("top-secret-stuff"))
        fake_stdout.channel.recv_exit_status.return_value = 0

        out = host.run_shell_command(command, print_output=True, print_input=True)
        assert len(out) == 2

        status, output = out
        assert status is True

        fake_ssh.exec_command.assert_called_with(
            "sh -c 'echo top-secret-stuff'",
            get_pty=False,
        )

        fake_echo.assert_called_with(
            f"{host.print_prefix}>>> sh -c 'echo *MASKED*'",
            err=True,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_success_exit_code(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = (
            mock.MagicMock(),
            fake_stdout,
            mock.MagicMock(),
        )

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        command = "echo hi"
        fake_stdout.channel.recv_exit_status.return_value = 1

        out = host.run_shell_command(command, _success_exit_codes=[1])
        assert len(out) == 2
        assert out[0] is True

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_error(self, fake_ssh_client):
        fake_ssh = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_ssh.exec_command.return_value = (
            mock.MagicMock(),
            fake_stdout,
            mock.MagicMock(),
        )

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect(state)

        command = "echo hi"
        fake_stdout.channel.recv_exit_status.return_value = 1

        out = host.run_shell_command(command)
        assert len(out) == 2
        assert out[0] is False

    @mock.patch("pyinfra.connectors.util.getpass")
    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_sudo_password_automatic_prompt(
        self,
        fake_ssh_client,
        fake_getpass,
    ):
        fake_ssh = mock.MagicMock()
        first_fake_stdout = mock.MagicMock()
        second_fake_stdout = mock.MagicMock()
        third_fake_stdout = mock.MagicMock()
        probe_fake_stdout = mock.MagicMock()

        first_fake_stdout.__iter__.return_value = ["sudo: a password is required\r"]
        probe_fake_stdout.__iter__.return_value = ["sudo: a password is required"]
        second_fake_stdout.__iter__.return_value = ["/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"]

        fake_ssh.exec_command.side_effect = [
            (
                mock.MagicMock(),
                first_fake_stdout,
                mock.MagicMock(),
            ),  # command w/o sudo password
            (
                mock.MagicMock(),
                probe_fake_stdout,
                mock.MagicMock(),
            ),  # C locale sudo password probe
            (
                mock.MagicMock(),
                second_fake_stdout,
                mock.MagicMock(),
            ),  # SUDO_ASKPASS_COMMAND
            (
                mock.MagicMock(),
                third_fake_stdout,
                mock.MagicMock(),
            ),  # command with sudo pw
        ]

        fake_ssh_client.return_value = fake_ssh
        fake_getpass.return_value = "password"

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        command = "echo Šablony"
        first_fake_stdout.channel.recv_exit_status.return_value = 1
        probe_fake_stdout.channel.recv_exit_status.return_value = 0
        second_fake_stdout.channel.recv_exit_status.return_value = 0
        third_fake_stdout.channel.recv_exit_status.return_value = 0

        out = host.run_shell_command(command, _sudo=True, print_output=True)
        assert len(out) == 2

        status, output = out
        assert status is True

        fake_ssh.exec_command.assert_any_call(("sudo -H -n sh -c 'echo Šablony'"), get_pty=False)
        fake_ssh.exec_command.assert_any_call(
            "sh -c 'env LC_ALL=C sudo -n true || true'", get_pty=False
        )

        fake_ssh.exec_command.assert_called_with(
            (
                "env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX "
                "PYINFRA_SUDO_PASSWORD=password "
                "sudo -H -A -k sh -c 'echo Šablony'"
            ),
            get_pty=False,
        )

    @mock.patch("pyinfra.connectors.util.getpass")
    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_run_shell_command_sudo_password_automatic_prompt_with_special_chars_in_password(
        self,
        fake_ssh_client,
        fake_getpass,
    ):
        fake_ssh = mock.MagicMock()
        first_fake_stdout = mock.MagicMock()
        second_fake_stdout = mock.MagicMock()
        third_fake_stdout = mock.MagicMock()
        probe_fake_stdout = mock.MagicMock()

        first_fake_stdout.__iter__.return_value = ["sudo: a password is required\r"]
        probe_fake_stdout.__iter__.return_value = ["sudo: a password is required"]
        second_fake_stdout.__iter__.return_value = ["/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"]

        fake_ssh.exec_command.side_effect = [
            (
                mock.MagicMock(),
                first_fake_stdout,
                mock.MagicMock(),
            ),  # command w/o sudo password
            (
                mock.MagicMock(),
                probe_fake_stdout,
                mock.MagicMock(),
            ),  # C locale sudo password probe
            (
                mock.MagicMock(),
                second_fake_stdout,
                mock.MagicMock(),
            ),  # SUDO_ASKPASS_COMMAND
            (
                mock.MagicMock(),
                third_fake_stdout,
                mock.MagicMock(),
            ),  # command with sudo pw
        ]

        fake_ssh_client.return_value = fake_ssh
        fake_getpass.return_value = "p@ss'word';"

        inventory = make_inventory(hosts=("somehost",))
        State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        command = "echo Šablony"
        first_fake_stdout.channel.recv_exit_status.return_value = 1
        probe_fake_stdout.channel.recv_exit_status.return_value = 0
        second_fake_stdout.channel.recv_exit_status.return_value = 0
        third_fake_stdout.channel.recv_exit_status.return_value = 0

        out = host.run_shell_command(command, _sudo=True, print_output=True)
        assert len(out) == 2

        status, output = out
        assert status is True

        fake_ssh.exec_command.assert_any_call(("sudo -H -n sh -c 'echo Šablony'"), get_pty=False)
        fake_ssh.exec_command.assert_any_call(
            "sh -c 'env LC_ALL=C sudo -n true || true'", get_pty=False
        )

        fake_ssh.exec_command.assert_called_with(
            (
                "env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX "
                """PYINFRA_SUDO_PASSWORD='p@ss'"'"'word'"'"';' """
                "sudo -H -A -k sh -c 'echo Šablony'"
            ),
            get_pty=False,
        )

    # SSH file put/get tests
    #

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.util.getpass")
    def test_run_shell_command_retry_for_sudo_password(
        self,
        fake_getpass,
        fake_ssh_client,
    ):
        fake_getpass.return_value = "PASSWORD"

        fake_ssh = mock.MagicMock()
        fake_stdin = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_stderr = ["sudo: a password is required"]
        fake_ssh.exec_command.return_value = fake_stdin, fake_stdout, fake_stderr

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect(state)
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"

        command = "echo hi"
        return_values = [1, 0, 0]  # fail, then the sudo password probe and the retry succeed
        fake_stdout.channel.recv_exit_status.side_effect = lambda: return_values.pop(0)

        out = host.run_shell_command(command, _sudo=True)
        assert len(out) == 2
        assert out[0] is True
        assert fake_getpass.called
        fake_ssh.exec_command.assert_any_call(
            "sh -c 'env LC_ALL=C sudo -n true || true'", get_pty=False
        )
        fake_ssh.exec_command.assert_called_with(
            "env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX "
            "PYINFRA_SUDO_PASSWORD=PASSWORD sudo -H -A -k sh -c 'echo hi'",
            get_pty=False,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.util.getpass")
    def test_run_shell_command_retry_for_sudo_rs_password(
        self,
        fake_getpass,
        fake_ssh_client,
    ):
        # sudo-rs (the Rust replacement, default in Ubuntu 25.10+) prints a different message
        # when it cannot prompt non-interactively; the retry path should recognize it too.
        fake_getpass.return_value = "PASSWORD"

        fake_ssh = mock.MagicMock()
        fake_stdin = mock.MagicMock()
        fake_stdout = mock.MagicMock()
        fake_stderr = ["sudo-rs: interactive authentication is required"]
        fake_ssh.exec_command.return_value = fake_stdin, fake_stdout, fake_stderr

        fake_ssh_client.return_value = fake_ssh

        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect(state)
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX"

        command = "echo hi"
        return_values = [1, 0, 0]  # fail, then the sudo password probe and the retry succeed
        fake_stdout.channel.recv_exit_status.side_effect = lambda: return_values.pop(0)

        out = host.run_shell_command(command, _sudo=True)
        assert len(out) == 2
        assert out[0] is True
        assert fake_getpass.called
        fake_ssh.exec_command.assert_any_call(
            "sh -c 'env LC_ALL=C sudo -n true || true'", get_pty=False
        )
        fake_ssh.exec_command.assert_called_with(
            "env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass-XXXXXXXXXXXX "
            "PYINFRA_SUDO_PASSWORD=PASSWORD sudo -H -A -k sh -c 'echo hi'",
            get_pty=False,
        )

    # SSH file put/get tests
    #

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                )

        assert status is True

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "not-another-file",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_sudo(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 0
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not another file",
                    print_output=True,
                    _sudo=True,
                    _sudo_user="ubuntu",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sh -c 'setfacl -m u:ubuntu:r "
                        "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'cp /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24 '\"'\"'not another file'\"'\"''"  # noqa: E501
                    ),
                    get_pty=False,
                ),
                mock.call(
                    ("sh -c 'rm -f /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"),
                    get_pty=False,
                ),
            ],
        )

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_sudo_retries_freebsd_nfsv4_acl(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        def make_command_result(return_code, stderr_lines=None):
            stdout_mock = mock.MagicMock()
            stdout_mock.channel.recv_exit_status.return_value = return_code
            stdout_mock.__iter__.return_value = iter([])
            stderr_mock = mock.MagicMock()
            stderr_mock.__iter__.return_value = iter(stderr_lines or [])
            return mock.MagicMock(), stdout_mock, stderr_mock

        fake_ssh_client().exec_command.side_effect = [
            make_command_result(
                1,
                [
                    "setfacl: /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24: "
                    "branding mismatch; existing ACL is NFSv4, entry to be merged is POSIX.1e",
                ],
            ),
            make_command_result(0),
            make_command_result(0),
            make_command_result(0),
        ]

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not another file",
                    remote_temp_filename="/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24",
                    print_output=True,
                    _sudo=True,
                    _sudo_user="root",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sh -c 'setfacl -m u:root:r "
                        "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "sh -c 'setfacl -m u:root:r::allow "
                        "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "sudo -H -n -u root sh -c 'cp /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24 '\"'\"'not another file'\"'\"''"  # noqa: E501
                    ),
                    get_pty=False,
                ),
                mock.call(
                    ("sh -c 'rm -f /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"),
                    get_pty=False,
                ),
            ],
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_doas(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 0
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not another file",
                    print_output=True,
                    _doas=True,
                    _doas_user="ubuntu",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sh -c 'setfacl -m u:ubuntu:r "
                        "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "doas -n -u ubuntu sh -c 'cp /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24 '\"'\"'not another file'\"'\"''"  # noqa: E501
                    ),
                    get_pty=False,
                ),
                mock.call(
                    ("sh -c 'rm -f /tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24'"),
                    get_pty=False,
                ),
            ],
        )

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "/tmp/pyinfra-de01e82cb691e8a31369da3c7c8f17341c44ac24",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_su_user_fail_acl(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 1
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                    _su_user="centos",
                )

        assert status is False

        fake_ssh_client().exec_command.assert_called_with(
            ("sh -c 'setfacl -m u:centos:r /tmp/pyinfra-43db9984686317089fefcf2e38de527e4cb44487'"),
            get_pty=False,
        )

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "/tmp/pyinfra-43db9984686317089fefcf2e38de527e4cb44487",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_su_user_fail_copy(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())

        host = inventory.get_host("anotherhost")
        assert isinstance(host, Host)
        host.connect()

        stdout_mock = mock.MagicMock()
        exit_codes = [0, 0, 1]
        stdout_mock.channel.recv_exit_status.side_effect = lambda: exit_codes.pop(0)
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    fake_open(),
                    "not-another-file",
                    print_output=True,
                    _su_user="centos",
                )

        assert status is False

        fake_ssh_client().exec_command.assert_any_call(
            ("sh -c 'setfacl -m u:centos:r /tmp/pyinfra-43db9984686317089fefcf2e38de527e4cb44487'"),
            get_pty=False,
        )

        fake_ssh_client().exec_command.assert_any_call(
            (
                "su centos -c 'sh -c '\"'\"'cp "
                "/tmp/pyinfra-43db9984686317089fefcf2e38de527e4cb44487 "
                "not-another-file'\"'\"''"
            ),
            get_pty=False,
        )

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "/tmp/pyinfra-43db9984686317089fefcf2e38de527e4cb44487",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_put_file_sudo_custom_temp_file(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 0
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.put_file(
                    "not-a-file",
                    "not another file",
                    print_output=True,
                    _sudo=True,
                    _sudo_user="ubuntu",
                    remote_temp_filename="/a-different-tempfile",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_called_with(
            ("sh -c 'rm -f /a-different-tempfile'"),
            get_pty=False,
        )

        fake_sftp_client.from_transport().putfo.assert_called_with(
            fake_open(),
            "/a-different-tempfile",
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_file(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.get_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                )

        assert status is True

        fake_sftp_client.from_transport().getfo.assert_called_with(
            "not-a-file",
            mock.ANY,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_file_failure_leaves_local_file_alone(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        fake_sftp_client.from_transport().getfo.side_effect = PermissionError(
            13,
            "Permission denied",
        )

        with TemporaryDirectory() as temp_dir:
            local_file = Path(temp_dir) / "existing-file"
            local_file.write_bytes(b"do not truncate me")

            with ctx_state.use(state):
                with self.assertRaises(PermissionError):
                    host.get_file("not-a-file", str(local_file))

            assert local_file.read_bytes() == b"do not truncate me"

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_file_sudo(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 0
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.get_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                    _sudo=True,
                    _sudo_user="ubuntu",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'cp not-a-file "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508 && chmod +r /tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'"  # noqa
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'rm -f "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'"
                    ),
                    get_pty=False,
                ),
            ],
        )

        fake_sftp_client.from_transport().getfo.assert_called_with(
            "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508",
            mock.ANY,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    def test_get_file_sudo_copy_fail(self, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 1
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        with ctx_state.use(state):
            status = host.get_file(
                "not-a-file",
                "not-another-file",
                print_output=True,
                _sudo=True,
                _sudo_user="ubuntu",
            )

        assert status is False

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'cp not-a-file "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508 && chmod +r /tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'"  # noqa
                    ),
                    get_pty=False,
                ),
            ],
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_file_sudo_remove_fail(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.side_effect = [0, 1]
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.get_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                    _sudo=True,
                    _sudo_user="ubuntu",
                )

        assert status is False

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'cp not-a-file "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508 && chmod +r /tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'"  # noqa
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "sudo -H -n -u ubuntu sh -c 'rm -f "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'"
                    ),
                    get_pty=False,
                ),
            ],
        )

        fake_sftp_client.from_transport().getfo.assert_called_with(
            "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508",
            mock.ANY,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_file_su_user(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        host = inventory.get_host("somehost")
        host.connect()

        stdout_mock = mock.MagicMock()
        stdout_mock.channel.recv_exit_status.return_value = 0
        fake_ssh_client().exec_command.return_value = (
            mock.MagicMock(),
            stdout_mock,
            mock.MagicMock(),
        )

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                status = host.get_file(
                    "not-a-file",
                    "not-another-file",
                    print_output=True,
                    _su_user="centos",
                )

        assert status is True

        fake_ssh_client().exec_command.assert_has_calls(
            [
                mock.call(
                    (
                        "su centos -c 'sh -c '\"'\"'cp not-a-file "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508 && chmod +r "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'\"'\"''"
                    ),
                    get_pty=False,
                ),
                mock.call(
                    (
                        "su centos -c 'sh -c '\"'\"'rm -f "
                        "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508'\"'\"''"
                    ),
                    get_pty=False,
                ),
            ],
        )

        fake_sftp_client.from_transport().getfo.assert_called_with(
            "/tmp/pyinfra-e9c0d3c8ffca943daa0e75511b0a09c84b59c508",
            mock.ANY,
        )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.SFTPClient")
    def test_get_sftp_fail(self, fake_sftp_client, fake_ssh_client):
        inventory = make_inventory(hosts=("anotherhost",))
        state = State(inventory, Config())
        host = inventory.get_host("anotherhost")
        host.connect()

        fake_sftp_client.from_transport.side_effect = make_raise_exception_function(SSHException)

        fake_open = mock.mock_open(read_data="test!")
        with mock.patch("pyinfra.api.util.open", fake_open, create=True):
            with ctx_state.use(state):
                with self.assertRaises(ConnectError):
                    host.put_file(
                        "not-a-file",
                        "not-another-file",
                        print_output=True,
                    )

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.sleep")
    def test_ssh_connect_fail_retry(self, fake_sleep, fake_ssh_client):
        for exception_class in (
            SSHException,
            gaierror,
            socket_error,
            EOFError,
        ):
            fake_sleep.reset_mock()
            fake_ssh_client.reset_mock()

            inventory = make_inventory(
                hosts=("unresposivehost",), override_data={"ssh_connect_retries": 1}
            )
            State(inventory, Config())

            unresposivehost = inventory.get_host("unresposivehost")
            assert unresposivehost.data.ssh_connect_retries == 1

            fake_ssh_client().connect.side_effect = exception_class()

            with self.assertRaises(ConnectError):
                unresposivehost.connect(show_errors=False, raise_exceptions=True)

            fake_sleep.assert_called_once()
            assert fake_ssh_client().connect.call_count == 2

    @mock.patch("pyinfra.connectors.ssh.SSHClient")
    @mock.patch("pyinfra.connectors.ssh.sleep")
    def test_ssh_connect_fail_success(self, fake_sleep, fake_ssh_client):
        for exception_class in (
            SSHException,
            gaierror,
            socket_error,
            EOFError,
        ):
            fake_sleep.reset_mock()
            fake_ssh_client.reset_mock()

            inventory = make_inventory(
                hosts=("unresposivehost",), override_data={"ssh_connect_retries": 1}
            )
            State(inventory, Config())

            unresposivehost = inventory.get_host("unresposivehost")
            assert unresposivehost.data.ssh_connect_retries == 1

            fake_ssh_client().connect.side_effect = [
                exception_class(),
                mock.MagicMock(),
            ]

            unresposivehost.connect(show_errors=False, raise_exceptions=True)
            fake_sleep.assert_called_once()
            assert fake_ssh_client().connect.call_count == 2


class FakeSecurityOptions:
    key_types = ["rsa-sha2-512", "ssh-ed25519"]


class FakeSocketWithKey:
    def __init__(self, server_key):
        self.server_key = server_key


class FakeTransport:
    def __init__(self, sock, disabled_algorithms=None):
        self.server_key = sock.server_key

    def use_compression(self, compress):
        pass

    def start_client(self, timeout=None):
        pass

    def get_remote_server_key(self):
        return self.server_key

    def get_security_options(self):
        return FakeSecurityOptions()


def connect_with_parsed_ssh_config(client, ssh_config, connect_name, host_keys, server_key):
    with (
        mock.patch("paramiko.client.SSHClient._auth", return_value=None),
        mock.patch(
            "pyinfra.connectors.sshuserclient.client.get_host_keys",
            return_value=host_keys,
        ),
        mock.patch(
            "pyinfra.connectors.sshuserclient.client.get_ssh_config",
            return_value=ssh_config,
        ),
    ):
        client.connect(
            connect_name,
            sock=FakeSocketWithKey(server_key),
            transport_factory=FakeTransport,
        )
    return client


def connect_with_ssh_config(config_text, connect_name, host_keys, server_key, client=None):
    from io import StringIO

    from pyinfra.connectors.sshuserclient.config import SSHConfig

    ssh_config = SSHConfig()
    ssh_config.parse(StringIO(config_text))
    client = client or SSHUserClient()
    return connect_with_parsed_ssh_config(client, ssh_config, connect_name, host_keys, server_key)


class TestSSHHostKeyAlias(TestCase):
    def _connect_with_alias(self, host_keys, server_key, port=None, known_hosts_file=None):
        config_text = "Host rhost\n  HostName 10.0.0.2\n  HostKeyAlias rhost-alias\n"
        if port is not None:
            config_text += f"  Port {port}\n"
        if known_hosts_file is not None:
            config_text += f"  UserKnownHostsFile {known_hosts_file}\n"
            config_text += "  StrictHostKeyChecking accept-new\n"
        return connect_with_ssh_config(config_text, "rhost", host_keys, server_key)

    def test_host_key_alias_key_accepted_over_conflicting_hostname_key(self):
        from paramiko import HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("10.0.0.2", "ssh-rsa", hostname_key)

        client = self._connect_with_alias(host_keys, alias_key)

        assert client._host_keys is host_keys
        assert host_keys.lookup("10.0.0.2")["ssh-rsa"] is hostname_key

    def test_conflicting_hostname_key_rejected_when_host_key_alias_exists(self):
        from paramiko import BadHostKeyException, HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("10.0.0.2", "ssh-rsa", hostname_key)

        with self.assertRaises(BadHostKeyException):
            self._connect_with_alias(host_keys, hostname_key)

    def test_host_key_alias_key_accepted_with_non_default_port(self):
        from paramiko import HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("[10.0.0.2]:2222", "ssh-rsa", hostname_key)

        client = self._connect_with_alias(host_keys, alias_key, port=2222)

        assert client._host_keys is host_keys
        assert host_keys.lookup("[10.0.0.2]:2222")["ssh-rsa"] is hostname_key

    def test_conflicting_hostname_key_rejected_with_non_default_port(self):
        from paramiko import BadHostKeyException, HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("[10.0.0.2]:2222", "ssh-rsa", hostname_key)

        with self.assertRaises(BadHostKeyException):
            self._connect_with_alias(host_keys, hostname_key, port=2222)

    def test_missing_alias_key_is_saved_under_alias_not_hostname(self):
        from paramiko import HostKeys, RSAKey

        server_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("[10.0.0.2]:2222", "ssh-rsa", hostname_key)
        physical_line = f"[10.0.0.2]:2222 ssh-rsa {hostname_key.get_base64()}"
        with TemporaryDirectory() as temp_dir:
            known_hosts_file = Path(temp_dir) / "known_hosts"
            known_hosts_file.write_text(physical_line + "\n")
            self._connect_with_alias(
                host_keys,
                server_key,
                port=2222,
                known_hosts_file=known_hosts_file,
            )

            lines = known_hosts_file.read_text().splitlines()

        assert len(lines) == 2
        assert lines[0] == physical_line
        assert lines[1].split()[0] == "rhost-alias"

    def test_alias_wrapper_isolated_from_shared_host_keys(self):
        from paramiko import HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        replacement_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("10.0.0.2", "ssh-rsa", hostname_key)
        wrapper = HostKeyAliasHostKeys(host_keys, "10.0.0.2", "rhost-alias")

        wrapper.lookup("10.0.0.2")["ssh-rsa"] = replacement_key
        wrapper.add("10.0.0.2", "ssh-rsa", replacement_key)

        assert host_keys.lookup("rhost-alias")["ssh-rsa"] is alias_key
        assert host_keys.lookup("10.0.0.2")["ssh-rsa"] is hostname_key

    def test_alias_wrapper_items_keep_physical_key_identity(self):
        from paramiko import HostKeys, RSAKey

        alias_key = RSAKey.generate(1024)
        hostname_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        host_keys.add("10.0.0.2", "ssh-rsa", hostname_key)
        wrapper = HostKeyAliasHostKeys(host_keys, "10.0.0.2", "rhost-alias")

        items = dict(wrapper.items())

        assert items["10.0.0.2"]["ssh-rsa"] is hostname_key
        assert items["rhost-alias"]["ssh-rsa"] is alias_key

    def test_repeated_physical_keys_keep_lookup_precedence_when_saving_alias(self):
        from paramiko import AutoAddPolicy, HostKeys, RSAKey
        from paramiko.hostkeys import HostKeyEntry

        class SaveHostKeysPolicy(AutoAddPolicy):
            def missing_host_key(self, client, hostname, key):
                client._host_keys.add(hostname, key.get_name(), key)
                if client._host_keys_filename is not None:
                    client.save_host_keys(client._host_keys_filename)

        first_key = RSAKey.generate(1024)
        second_key = RSAKey.generate(1024)
        server_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys._entries.extend(
            [
                HostKeyEntry(["10.0.0.2"], first_key),
                HostKeyEntry(["10.0.0.2"], second_key),
            ]
        )

        with TemporaryDirectory() as temp_dir:
            known_hosts_file = Path(temp_dir) / "known_hosts"
            known_hosts_file.write_text("")
            with mock.patch(
                "pyinfra.connectors.sshuserclient.client.get_missing_host_key_policy",
                return_value=SaveHostKeysPolicy(),
            ):
                self._connect_with_alias(
                    host_keys,
                    server_key,
                    known_hosts_file=known_hosts_file,
                )

            saved_lines = known_hosts_file.read_text().splitlines()

        physical_lines = [line for line in saved_lines if line.startswith("10.0.0.2 ")]
        assert len(physical_lines) == 1
        assert physical_lines[0].split()[2] == first_key.get_base64()
        assert any(line.split()[0] == "rhost-alias" for line in saved_lines)

        round_tripped = HostKeys()
        for line in saved_lines:
            entry = HostKeyEntry.from_line(line)
            assert entry is not None
            round_tripped._entries.append(entry)
        assert round_tripped.lookup("10.0.0.2")["ssh-rsa"].asbytes() == first_key.asbytes()

    def test_alias_wrapper_preserves_plain_key_after_matching_hashed_entry(self):
        from paramiko import HostKeys, RSAKey

        hashed_key = RSAKey.generate(1024)
        plain_key = RSAKey.generate(1024)
        accepted_alias_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        hashed_hostname = HostKeys.hash_host("10.0.0.2", "MTIzNDU2Nzg5MDEyMzQ1Njc4OTA=")
        host_keys.add(hashed_hostname, "ssh-rsa", hashed_key)
        host_keys.add("10.0.0.2", "ssh-rsa", plain_key)
        wrapper = HostKeyAliasHostKeys(host_keys, "10.0.0.2", "rhost-alias")

        items = dict(wrapper.items())

        assert items[hashed_hostname]["ssh-rsa"] is hashed_key
        assert items["10.0.0.2"]["ssh-rsa"] is plain_key

        wrapper.add("rhost-alias", "ssh-rsa", accepted_alias_key)
        _copy_new_host_keys(wrapper, host_keys)

        assert any(
            entry.key is plain_key for entry in host_keys._entries if "10.0.0.2" in entry.hostnames
        )
        assert any(
            entry.key is accepted_alias_key
            for entry in host_keys._entries
            if "rhost-alias" in entry.hostnames
        )

    def test_system_host_keys_unwrapped_for_later_aliasless_connection(self):
        from io import StringIO

        from paramiko import HostKeys, RSAKey

        from pyinfra.connectors.sshuserclient.config import SSHConfig

        alias_key = RSAKey.generate(1024)
        physical_key = RSAKey.generate(1024)
        host_keys = HostKeys()
        host_keys.add("rhost-alias", "ssh-rsa", alias_key)
        config_text = (
            "Host rhost\n"
            "  HostName 10.0.0.2\n"
            "  HostKeyAlias rhost-alias\n"
            "  StrictHostKeyChecking yes\n"
            "Host plain\n"
            "  HostName 10.0.0.2\n"
            "  StrictHostKeyChecking yes\n"
        )
        ssh_config = SSHConfig()
        ssh_config.parse(StringIO(config_text))

        client = SSHUserClient()
        system_host_keys = HostKeys()
        system_host_keys.add("10.0.0.2", "ssh-rsa", physical_key)
        client._system_host_keys = system_host_keys

        connect_with_parsed_ssh_config(client, ssh_config, "rhost", host_keys, alias_key)
        assert client._system_host_keys is system_host_keys
        assert not isinstance(client._policy, HostKeyAliasPolicy)

        connect_with_parsed_ssh_config(client, ssh_config, "plain", host_keys, physical_key)
        assert client._system_host_keys is system_host_keys
        assert not isinstance(client._policy, HostKeyAliasPolicy)


def test_host_certificate_ca_must_match_host_key_alias(ssh_ca_keypair):
    from paramiko import HostKeys
    from paramiko.ed25519key import Ed25519Key

    host_keys = HostKeys()
    ca_key_type, ca_key_data, *_ = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().split()
    _add_cert_authority(host_keys, "10.0.0.2", ca_key_type, ca_key_data)

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))
    config_text = (
        "Host rhost\n  HostName 10.0.0.2\n  HostKeyAlias rhost-alias\n  StrictHostKeyChecking yes\n"
    )

    try:
        connect_with_ssh_config(config_text, "rhost", host_keys, server_key)
    except SSHException as e:
        assert "No host key for rhost-alias" in str(e)
    else:
        raise AssertionError("certificate signed by a physical-host CA was accepted for the alias")


def test_host_certificate_identity_uses_host_key_alias(ssh_ca_keypair):
    from paramiko import HostKeys
    from paramiko.ed25519key import Ed25519Key

    host_keys = HostKeys()
    ca_key_type, ca_key_data, *_ = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().split()
    _add_cert_authority(host_keys, "rhost-alias", ca_key_type, ca_key_data)

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["host_cert"]))
    config_text = (
        "Host rhost\n  HostName 10.0.0.2\n  HostKeyAlias rhost-alias\n  StrictHostKeyChecking yes\n"
    )

    connect_with_ssh_config(config_text, "rhost", host_keys, server_key)


def test_host_certificate_wrong_principal_rejected_with_alias_ca(ssh_ca_keypair):
    from paramiko import HostKeys
    from paramiko.ed25519key import Ed25519Key

    host_keys = HostKeys()
    ca_key_type, ca_key_data, *_ = ssh_ca_keypair["ca_key"].with_suffix(".pub").read_text().split()
    _add_cert_authority(host_keys, "rhost-alias", ca_key_type, ca_key_data)

    server_key = Ed25519Key(filename=str(ssh_ca_keypair["host_key"]))
    server_key.load_certificate(str(ssh_ca_keypair["wrong_principal_host_cert"]))
    config_text = (
        "Host rhost\n  HostName 10.0.0.2\n  HostKeyAlias rhost-alias\n  StrictHostKeyChecking yes\n"
    )

    try:
        connect_with_ssh_config(config_text, "rhost", host_keys, server_key)
    except SSHException as e:
        assert "No host key for rhost-alias" in str(e)
    else:
        raise AssertionError("certificate without the alias principal was accepted")


def connect_with_ssh_config_file(client, config_file, connect_name, server_key):
    with mock.patch("paramiko.client.SSHClient._auth", return_value=None):
        client.connect(
            connect_name,
            _pyinfra_ssh_config_file=str(config_file),
            sock=FakeSocketWithKey(server_key),
            transport_factory=FakeTransport,
        )


def test_reconnect_rejects_changed_key_after_accept_new(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    config_file = tmp_path / "ssh_config"
    config_file.write_text(
        "Host myhost\n"
        "  HostName 10.0.0.2\n"
        f"  UserKnownHostsFile {known_hosts.as_posix()}\n"
        "  StrictHostKeyChecking accept-new\n"
    )
    get_host_keys.cache = {}
    get_ssh_config.cache = {}
    first_key = paramiko.RSAKey.generate(1024)
    changed_key = paramiko.RSAKey.generate(1024)

    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", first_key)
    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", first_key)

    with pytest.raises(paramiko.BadHostKeyException):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", changed_key)

    assert known_hosts.read_text().splitlines() == [f"10.0.0.2 ssh-rsa {first_key.get_base64()}"]


def test_connect_uses_system_known_hosts_from_ssh_config(tmp_path):
    user_known_hosts = tmp_path / "user_known_hosts"
    global_known_hosts = tmp_path / "ssh_known_hosts"
    key = paramiko.RSAKey.generate(1024)
    global_known_hosts.write_text(f"10.0.0.2 ssh-rsa {key.get_base64()}\n")
    config_file = tmp_path / "ssh_config"
    config_file.write_text(
        "Host myhost\n"
        "  HostName 10.0.0.2\n"
        f"  UserKnownHostsFile {user_known_hosts.as_posix()}\n"
        f"  GlobalKnownHostsFile {global_known_hosts.as_posix()}\n"
        "  StrictHostKeyChecking yes\n"
    )
    get_host_keys.cache = {}
    get_ssh_config.cache = {}

    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", key)

    assert not user_known_hosts.exists()


def test_connect_rejects_revoked_known_host_key(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    key = paramiko.RSAKey.generate(1024)
    known_hosts.write_text(
        f"10.0.0.2 ssh-rsa {key.get_base64()}\n@revoked * ssh-rsa {key.get_base64()}\n"
    )
    config_file = tmp_path / "ssh_config"
    config_file.write_text(
        "Host myhost\n"
        "  HostName 10.0.0.2\n"
        f"  UserKnownHostsFile {known_hosts.as_posix()}\n"
        "  StrictHostKeyChecking yes\n"
    )
    get_host_keys.cache = {}
    get_ssh_config.cache = {}

    with pytest.raises(SSHException, match="revoked"):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", key)


def test_connect_rejects_revoked_known_host_key_with_alias(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    key = paramiko.RSAKey.generate(1024)
    known_hosts.write_text(f"@revoked rhost-alias ssh-rsa {key.get_base64()}\n")
    get_host_keys.cache = {}
    host_keys = get_host_keys((str(known_hosts),))
    config_text = (
        "Host rhost\n  HostName 10.0.0.2\n  HostKeyAlias rhost-alias\n  StrictHostKeyChecking yes\n"
    )

    with pytest.raises(SSHException, match="revoked"):
        connect_with_ssh_config(config_text, "rhost", host_keys, key)


def test_connect_fails_closed_on_unreadable_known_hosts(tmp_path):
    known_hosts = tmp_path / "known_hosts"
    known_hosts.mkdir()
    key = paramiko.RSAKey.generate(1024)
    config_file = tmp_path / "ssh_config"
    config_file.write_text(
        "Host myhost\n"
        "  HostName 10.0.0.2\n"
        f"  UserKnownHostsFile {known_hosts.as_posix()}\n"
        "  StrictHostKeyChecking accept-new\n"
    )
    get_host_keys.cache = {}
    get_ssh_config.cache = {}

    with pytest.raises(SSHException, match="Failed to read known hosts file"):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", key)


def _write_known_hosts_config(tmp_path, user, global_=None, policy="accept-new"):
    user_file = tmp_path / "user_known_hosts"
    global_file = tmp_path / "global_known_hosts"
    user_file.write_text(user)
    if global_ is not None:
        global_file.write_text(global_)
    config_file = tmp_path / "ssh_config"
    config_file.write_text(
        "Host myhost\n"
        "  HostName 10.0.0.2\n"
        f"  UserKnownHostsFile {user_file.as_posix()}\n"
        f"  GlobalKnownHostsFile {global_file.as_posix()}\n"
        f"  StrictHostKeyChecking {policy}\n"
    )
    get_host_keys.cache = {}
    get_ssh_config.cache = {}
    return config_file, user_file


def _known_hosts_line(key, hostname="10.0.0.2", marker=""):
    return f"{marker}{hostname} ssh-rsa {key.get_base64()}\n"


@pytest.mark.parametrize("policy", ["accept-new", "ask", "no", "yes"])
@pytest.mark.parametrize("hashed", [False, True])
def test_connect_rejects_new_key_when_known_key_is_revoked(tmp_path, policy, hashed):
    revoked_key, other_key = (paramiko.RSAKey.generate(1024) for _ in range(2))
    hostname = paramiko.HostKeys.hash_host("10.0.0.2") if hashed else "10.0.0.2"
    config_file, user_file = _write_known_hosts_config(
        tmp_path,
        user=_known_hosts_line(revoked_key, hostname),
        global_=_known_hosts_line(revoked_key, "*", "@revoked "),
        policy=policy,
    )
    before = user_file.read_text()

    with pytest.raises(paramiko.BadHostKeyException) as e:
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", other_key)
    assert e.value.hostname == "10.0.0.2"

    with pytest.raises(SSHException, match="revoked"):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", revoked_key)
    assert user_file.read_text() == before


@pytest.mark.parametrize("hashed", [False, True])
@pytest.mark.parametrize("revoked_first", [False, True])
def test_connect_accepts_valid_key_next_to_revoked_key(tmp_path, hashed, revoked_first):
    revoked_key, valid_key = (paramiko.RSAKey.generate(1024) for _ in range(2))
    keys = [revoked_key, valid_key] if revoked_first else [valid_key, revoked_key]
    lines = [
        _known_hosts_line(key, paramiko.HostKeys.hash_host("10.0.0.2") if hashed else "10.0.0.2")
        for key in keys
    ]
    config_file, _ = _write_known_hosts_config(
        tmp_path,
        user="".join(lines) + _known_hosts_line(revoked_key, "*", "@revoked "),
        policy="yes",
    )

    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", valid_key)
    with pytest.raises(SSHException):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", revoked_key)


def test_connect_accepts_key_from_any_known_hosts_file(tmp_path):
    user_key, global_key, unknown_key = (paramiko.RSAKey.generate(1024) for _ in range(3))
    config_file, user_file = _write_known_hosts_config(
        tmp_path,
        user=_known_hosts_line(user_key),
        global_=_known_hosts_line(global_key),
    )

    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", user_key)
    connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", global_key)
    with pytest.raises(paramiko.BadHostKeyException):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", unknown_key)
    assert user_file.read_text() == _known_hosts_line(user_key)


def test_connect_skips_unreadable_global_known_hosts(tmp_path, caplog):
    key = paramiko.RSAKey.generate(1024)
    config_file, _ = _write_known_hosts_config(tmp_path, user=_known_hosts_line(key), policy="yes")
    (tmp_path / "global_known_hosts").mkdir()

    with caplog.at_level("WARNING", logger="pyinfra"):
        connect_with_ssh_config_file(SSHUserClient(), config_file, "myhost", key)
    assert "Skipping global known hosts file" in caplog.text


def _make_ssh_connector(data=None):
    inventory = make_inventory(hosts=(("somehost", data or {}),))
    state = State(inventory, Config())
    host = inventory.get_host("somehost")
    return ssh.SSHConnector(state, host)


def _run_connector_rsync(connector):
    captured = {}

    def fake_run_local(cmd, **kwargs):
        captured["cmd"] = cmd
        return 0, CommandOutput([])

    with (
        mock.patch("pyinfra.connectors.ssh.run_local_process", side_effect=fake_run_local),
        mock.patch(
            "pyinfra.connectors.ssh.execute_command_with_sudo_retry",
            side_effect=lambda host, sudo_args, fn, **kw: fn(),
        ),
    ):
        connector.rsync("src", "dest", flags=["-ax"])
    return captured["cmd"]


def test_strict_host_key_checking_default_remains_accept_new(tmp_path):
    connector = _make_ssh_connector()
    kwargs = connector.make_paramiko_kwargs()
    assert kwargs["_pyinfra_ssh_strict_host_key_checking"] == "accept-new"

    cfg = tmp_path / "ssh_config"
    cfg.write_text("Host somehost\n  StrictHostKeyChecking yes\n")
    get_ssh_config.cache = {}
    parsed = SSHUserClient().parse_config(
        "somehost",
        {},
        ssh_config_file=str(cfg),
        strict_host_key_checking=kwargs["_pyinfra_ssh_strict_host_key_checking"],
    )
    assert isinstance(parsed[3], AcceptNewPolicy)
    assert "StrictHostKeyChecking=accept-new" in _run_connector_rsync(connector)


def test_strict_host_key_checking_flag_honors_ssh_config_and_openssh_default(tmp_path):
    connector = _make_ssh_connector({"ssh_use_ssh_config_strict_host_key_checking": True})
    kwargs = connector.make_paramiko_kwargs()
    assert kwargs["_pyinfra_ssh_strict_host_key_checking"] is None

    cfg = tmp_path / "ssh_config"
    cfg.write_text("Host somehost\n  StrictHostKeyChecking yes\n")
    get_ssh_config.cache = {}
    parsed = SSHUserClient().parse_config(
        "somehost",
        {},
        ssh_config_file=str(cfg),
        strict_host_key_checking=kwargs["_pyinfra_ssh_strict_host_key_checking"],
    )
    assert isinstance(parsed[3], StrictPolicy)

    cfg_no_policy = tmp_path / "ssh_config_no_policy"
    cfg_no_policy.write_text("Host somehost\n  User someuser\n")
    get_ssh_config.cache = {}
    parsed_default = SSHUserClient().parse_config(
        "somehost",
        {},
        ssh_config_file=str(cfg_no_policy),
        strict_host_key_checking=kwargs["_pyinfra_ssh_strict_host_key_checking"],
    )
    assert isinstance(parsed_default[3], AskPolicy)

    assert "StrictHostKeyChecking=" not in _run_connector_rsync(connector)


def test_strict_host_key_checking_explicit_option_wins_over_flag():
    connector = _make_ssh_connector(
        {
            "ssh_use_ssh_config_strict_host_key_checking": True,
            "ssh_strict_host_key_checking": "yes",
        }
    )
    assert connector.make_paramiko_kwargs()["_pyinfra_ssh_strict_host_key_checking"] == "yes"
    assert "StrictHostKeyChecking=yes" in _run_connector_rsync(connector)

    connector_no = _make_ssh_connector({"ssh_strict_host_key_checking": "no"})
    assert connector_no.make_paramiko_kwargs()["_pyinfra_ssh_strict_host_key_checking"] == "no"
    assert "StrictHostKeyChecking=no" in _run_connector_rsync(connector_no)
