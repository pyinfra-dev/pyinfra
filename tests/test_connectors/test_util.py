from io import BytesIO, StringIO
from unittest import IsolatedAsyncioTestCase, TestCase, mock
from unittest.mock import MagicMock, patch

from pyinfra.api import Config, State, HiddenValue
from pyinfra.api.exceptions import PyinfraError
from pyinfra.connectors.util import (
    CommandOutput,
    OutputLine,
    _ensure_askpass_set_for_host,
    buffer_stdin_for_retry,
    copy_stream_to_sink,
    execute_command_with_sudo_retry,
    get_stdout_position_for_retry,
    make_unix_command,
    make_unix_command_for_host,
    read_output_buffers,
    remove_any_sudo_askpass_file,
    reset_stdout_for_retry,
)

from ..fake_ssh import FakeReader
from ..util import make_inventory


class TestMakeUnixCommandConnectorUtil(TestCase):
    def test_command(self):
        command = make_unix_command("echo Šablony")
        assert command.get_raw_value() == "sh -c 'echo Šablony'"

    def test_doas_command(self):
        command = make_unix_command("uptime", _doas=True)
        assert command.get_raw_value() == "doas -n sh -c uptime"

    def test_doas_user_command(self):
        command = make_unix_command("uptime", _doas=True, _doas_user="pyinfra")
        assert command.get_raw_value() == "doas -n -u pyinfra sh -c uptime"

    def test_doas_user_command_with_injection_attempt(self):
        command = make_unix_command("uptime", _doas=True, _doas_user="root; rm -rf /")
        assert command.get_raw_value() == ("doas -n -u 'root; rm -rf /' sh -c uptime")

    def test_dzdo_command(self):
        command = make_unix_command("uptime", _dzdo=True)
        assert command.get_raw_value() == "dzdo -H -n sh -c uptime"

    def test_dzdo_user_command(self):
        command = make_unix_command("uptime", _dzdo=True, _dzdo_user="pyinfra")
        assert command.get_raw_value() == "dzdo -H -n -u pyinfra sh -c uptime"

    def test_dzdo_user_command_with_injection_attempt(self):
        command = make_unix_command("uptime", _dzdo=True, _dzdo_user="root`id`")
        assert command.get_raw_value() == ("dzdo -H -n -u 'root`id`' sh -c uptime")

    def test_sudo_command(self):
        command = make_unix_command("uptime", _sudo=True)
        assert command.get_raw_value() == "sudo -H -n sh -c uptime"

    def test_sudo_multi_arg_command(self):
        command = make_unix_command("echo hi", _sudo=True, _preserve_sudo_env=True)
        assert command.get_raw_value() == "sudo -H -n -E sh -c 'echo hi'"

    def test_sudo_preserve_env_command(self):
        command = make_unix_command("uptime", _sudo=True, _preserve_sudo_env=True)
        assert command.get_raw_value() == "sudo -H -n -E sh -c uptime"

    def test_sudo_without_set_home_command(self):
        command = make_unix_command("uptime", _sudo=True, _sudo_set_home=False)
        assert command.get_raw_value() == "sudo -n sh -c uptime"

    def test_sudo_without_set_home_preserve_env_command(self):
        command = make_unix_command(
            "uptime", _sudo=True, _sudo_set_home=False, _preserve_sudo_env=True
        )
        assert command.get_raw_value() == "sudo -n -E sh -c uptime"

    def test_use_sudo_login_command(self):
        command = make_unix_command("uptime", _sudo=True, _use_sudo_login=True)
        assert command.get_raw_value() == "sudo -H -n -i sh -c uptime"

    def test_sudo_user_command(self):
        command = make_unix_command("uptime", _sudo=True, _sudo_user="pyinfra")
        assert command.get_raw_value() == "sudo -H -n -u pyinfra sh -c uptime"

    def test_sudo_user_command_with_injection_attempt(self):
        command = make_unix_command("uptime", _sudo=True, _sudo_user="root; touch /tmp/pwn")
        assert command.get_raw_value() == ("sudo -H -n -u 'root; touch /tmp/pwn' sh -c uptime")

    def test_sudo_password_askpass_path_quoted(self):
        command = make_unix_command(
            "uptime",
            _sudo=True,
            _sudo_password="secret",
            _sudo_askpass_path="/tmp/weird path; id",
        )
        # The askpass path contains shell metacharacters and must be quoted
        # so it cannot inject commands into the SUDO_ASKPASS env assignment.
        assert "SUDO_ASKPASS='/tmp/weird path; id'" in command.get_raw_value()

    def test_su_command(self):
        command = make_unix_command("uptime", _su_user="pyinfra")
        assert command.get_raw_value() == "su pyinfra -c 'sh -c uptime'"

    def test_su_command_with_injection_attempt(self):
        command = make_unix_command("uptime", _su_user="root$(id)")
        assert command.get_raw_value() == ("su 'root$(id)' -c 'sh -c uptime'")

    def test_su_multi_arg_command(self):
        command = make_unix_command("echo hi", _su_user="pyinfra")
        assert command.get_raw_value() == "su pyinfra -c 'sh -c '\"'\"'echo hi'\"'\"''"

    def test_use_su_login_command(self):
        command = make_unix_command("uptime", _su_user="pyinfra", _use_su_login=True)
        assert command.get_raw_value() == "su -l pyinfra -c 'sh -c uptime'"

    def test_preserve_su_env_command(self):
        command = make_unix_command("uptime", _su_user="pyinfra", _preserve_su_env=True)
        assert command.get_raw_value() == "su -m pyinfra -c 'sh -c uptime'"

    def test_su_shell_command(self):
        command = make_unix_command("uptime", _su_user="pyinfra", _su_shell="bash")
        assert command.get_raw_value() == "su -s $(command -v bash) pyinfra -c 'sh -c uptime'"

    def test_su_shell_command_with_injection_attempt(self):
        command = make_unix_command("uptime", _su_user="pyinfra", _su_shell="bash$(id)")
        # The injected `$(id)` must be safely quoted as a literal argument to
        # `command -v` rather than executed as a subshell.
        assert (
            command.get_raw_value() == "su -s $(command -v 'bash$(id)') pyinfra -c 'sh -c uptime'"
        )

    def test_su_password_command(self):
        command = make_unix_command(
            "uptime",
            _su_user="pyinfra",
            _su_password="mypassword",
            _su_askpass_path="/tmp/pyinfra-su-askpass-XXXX",
        )
        assert command.get_raw_value() == (
            "env PYINFRA_SU_PASSWORD=mypassword /tmp/pyinfra-su-askpass-XXXX "
            "| su pyinfra -c 'sh -c uptime'"
        )

    def test_command_env(self):
        command = make_unix_command(
            "uptime",
            _env={
                "key": "value",
                "anotherkey": "anothervalue",
            },
        )
        assert command.get_raw_value() in [
            "sh -c 'export key=value anotherkey=anothervalue && uptime'",
            "sh -c 'export anotherkey=anothervalue key=value && uptime'",
        ]

    def test_command_env_injection_attempt(self):
        command = make_unix_command(
            "uptime",
            _env={"KEY": 'value"; id; echo "'},
        )
        # The value contains shell metacharacters; it must be quoted as a
        # single literal token so it cannot inject additional commands.
        assert (
            command.get_raw_value()
            == "sh -c 'export '\"'\"'KEY=value\"; id; echo \"'\"'\"' && uptime'"
        )

    def test_command_env_hidden_value(self):
        command = make_unix_command(
            "uptime",
            _env={
                "KEY": HiddenValue("super-secret"),
            },
        )

        raw = command.get_raw_value()
        masked = command.get_masked_value()
        assert "super-secret" in raw
        assert "super-secret" not in masked
        assert "*MASKED*" in masked
        assert "KEY=*MASKED*" in masked

    def test_command_env_hidden_value_with_shell_chars(self):
        command = make_unix_command(
            "uptime",
            _env={
                "KEY": HiddenValue("abc; id; echo bad"),
            },
        )

        raw = command.get_raw_value()
        masked = command.get_masked_value()

        assert "abc; id; echo bad" in raw
        assert "abc; id; echo bad" not in masked
        assert "*MASKED*" in masked
        assert "KEY=*MASKED*" in masked

        # The raw command should still quote the assignment as one shell token.
        assert "'\"'\"'KEY=abc; id; echo bad'\"'\"'" in raw

    def test_command_chdir(self):
        command = make_unix_command("uptime", _chdir="/opt/somedir")
        assert command.get_raw_value() == "sh -c 'cd /opt/somedir && uptime'"

    def test_command_chdir_injection_attempt(self):
        command = make_unix_command("uptime", _chdir="/tmp; rm -rf / #")
        assert command.get_raw_value() == ("sh -c 'cd '\"'\"'/tmp; rm -rf / #'\"'\"' && uptime'")

    def test_custom_shell_command(self):
        command = make_unix_command("uptime", _shell_executable="bash")
        assert command.get_raw_value() == "bash -c uptime"

    def test_mixed_command(self):
        command = make_unix_command(
            "echo hi",
            _chdir="/opt/somedir",
            _env={"key": "value"},
            _sudo=True,
            _sudo_user="root",
            _preserve_sudo_env=True,
            _su_user="pyinfra",
            _shell_executable="bash",
        )
        assert command.get_raw_value() == (
            "sudo -H -n -E -u root "  # sudo bit
            "su pyinfra -c "  # su bit
            "'bash -c '\"'\"'cd /opt/somedir && export key=value "  # shell and export bit
            "&& echo hi'\"'\"''"  # command bit
        )

    def test_mixed_command_with_injection_attempts(self):
        command = make_unix_command(
            "echo hi",
            _chdir="/tmp; id",
            _env={"K": "v; id"},
            _sudo=True,
            _sudo_user="root$(id)",
            _su_user="pyinfra`id`",
            _su_shell="bash$(id)",
        )
        raw = command.get_raw_value()
        # None of the injected strings should appear unquoted. Every one of
        # them must be inside single-quotes somewhere in the output.
        assert "'root$(id)'" in raw
        assert "'pyinfra`id`'" in raw
        assert "'bash$(id)'" in raw
        # The chdir and env are embedded inside a nested sh -c, so check for
        # the escaped-single-quote form that shlex.quote produces.
        assert "/tmp; id" in raw
        assert "K=v; id" in raw
        # And the inner commands should survive through the layers of quoting.
        assert raw.endswith("'\"'\"''")

    def test_remove_any_sudo_askpass_file_quotes_path(self):
        commands = []

        host = MagicMock()
        host.connector_data = {
            "sudo_askpass_path__/tmp": "/tmp/weird path; id",
        }
        host.run_shell_command = lambda cmd: commands.append(cmd.get_raw_value())

        remove_any_sudo_askpass_file(host)

        assert commands == ["rm -f '/tmp/weird path; id' '/tmp/weird path; id'.*.called"]
        assert host.connector_data["sudo_askpass_path__/tmp"] is None

    def test_explicit_sudo_password_overrides_prompted_sudo_password(self):
        state = State(make_inventory(), Config())
        host = state.inventory.get_host("somehost")
        host.init(state)
        host.connector_data["prompted_sudo_password"] = "old-password"
        host.run_shell_command = MagicMock(  # type: ignore[method-assign]
            return_value=(True, CommandOutput([OutputLine("stdout", "/tmp/askpass-XYZ")])),
        )

        command = make_unix_command_for_host(
            state,
            host,
            "uptime",
            _sudo=True,
            _sudo_password="new-password",
        )
        assert command.get_raw_value() == (
            "env SUDO_ASKPASS=/tmp/askpass-XYZ PYINFRA_SUDO_PASSWORD=new-password "
            "sudo -H -A -k sh -c uptime"
        )

    def test_command_exists_su_config_only(self):
        """
        This tests covers a bug that appeared when `make_unix_command` is called
        with `_su_user=False` (default) but `SU_USER` set on the config object,
        resulting in an empty command output.
        """
        state = State(make_inventory(), Config(SU_USER=True))
        host = state.inventory.get_host("somehost")
        command = make_unix_command_for_host(state, host, "echo Šablony")
        assert command.get_raw_value() == "sh -c 'echo Šablony'"


class TestBufferStdinForRetry(TestCase):
    def test_materializes_a_one_shot_iterator(self):
        stdin = (line for line in ["header", "payload"])

        assert buffer_stdin_for_retry(stdin) == ("header", "payload")

    def test_leaves_reiterable_payloads_alone(self):
        stdin = ["header", "payload"]

        assert buffer_stdin_for_retry(stdin) is stdin

    def test_leaves_streams_alone(self):
        stdin = StringIO("header")

        assert buffer_stdin_for_retry(stdin) is stdin


class TestResetStdoutForRetry(TestCase):
    def test_preserves_prefix_before_initial_position(self):
        sink = BytesIO(b"header")
        sink.seek(len(b"header"))
        position = get_stdout_position_for_retry(sink)

        sink.write(b"attempt-1")
        reset_stdout_for_retry(sink, position)
        assert sink.getvalue() == b"header"
        assert sink.tell() == len(b"header")

        sink.write(b"attempt-2")
        assert sink.getvalue() == b"headerattempt-2"


class TestExecuteCommandWithSudoRetry(TestCase):
    """
    A command failing with a sudo password required line should only be re-executed
    when the command itself runs with sudo. Without `_sudo` the prompted password
    cannot change the outcome, so the failed result is returned as-is and the usual
    failure handling (fail_hosts, _ignore_errors, --fail-percent) applies
    (issue #940).

    Whether sudo needs a password is checked by probing `sudo -n` in the C locale, so
    sudo's translated messages never need matching (issue #1125).
    """

    PASSWORD_REQUIRED = "sudo: a password is required"
    INCORRECT_PASSWORD = "sudo: 1 incorrect password attempt"
    PROBE = "env LC_ALL=C sudo -n true || true"

    def _make_host(self, *probe_lines):
        state = State(make_inventory(hosts=("somehost",)), Config())
        host = state.inventory.get_host("somehost")
        host.init(state)
        host.run_shell_command = MagicMock(  # type: ignore[method-assign]
            return_value=(True, self._output(*probe_lines)),
        )
        return host

    @staticmethod
    def _output(*lines):
        return CommandOutput([OutputLine("stderr", line) for line in lines])

    @staticmethod
    def _probes(host):
        return [call.args[0].get_raw_value() for call in host.run_shell_command.call_args_list]

    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_on_ordinary_failure(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        execute_command = MagicMock(return_value=(1, self._output("boom")))

        return_code, output = execute_command_with_sudo_retry(
            host, {"_sudo": True}, execute_command
        )

        assert return_code == 1
        assert output.output == "boom"
        execute_command.assert_called_once_with()
        assert self._probes(host) == []
        fake_getpass.assert_not_called()

    @patch("pyinfra.connectors.util.logger")
    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_without_sudo(self, fake_getpass, fake_logger):
        host = self._make_host(self.PASSWORD_REQUIRED)
        execute_command = MagicMock(return_value=(1, self._output(self.PASSWORD_REQUIRED)))

        return_code, output = execute_command_with_sudo_retry(host, {}, execute_command)

        assert return_code == 1
        assert output.output == self.PASSWORD_REQUIRED
        execute_command.assert_called_once_with()
        assert self._probes(host) == [self.PROBE]
        fake_getpass.assert_not_called()
        fake_logger.warning.assert_called_once()
        assert "`_sudo=True`" in fake_logger.warning.call_args.args[0]
        # The warning carries the host prefix so it can be attributed on multi-host runs
        assert fake_logger.warning.call_args.args[1] == host.print_prefix

    @patch("pyinfra.connectors.util.logger")
    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_with_sudo_disabled(self, fake_getpass, fake_logger):
        # The rsync path passes an explicit `_sudo=False`
        host = self._make_host(self.PASSWORD_REQUIRED)
        execute_command = MagicMock(return_value=(1, self._output(self.PASSWORD_REQUIRED)))

        return_code, output = execute_command_with_sudo_retry(
            host, {"_sudo": False}, execute_command
        )

        assert return_code == 1
        execute_command.assert_called_once_with()
        fake_getpass.assert_not_called()
        fake_logger.warning.assert_called_once()

    @patch("pyinfra.connectors.util.logger")
    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_without_sudo_sudo_rs(self, fake_getpass, fake_logger):
        sudo_rs_required = "sudo-rs: interactive authentication is required"
        host = self._make_host(sudo_rs_required)
        execute_command = MagicMock(return_value=(1, self._output(sudo_rs_required)))

        return_code, _ = execute_command_with_sudo_retry(host, {}, execute_command)

        assert return_code == 1
        execute_command.assert_called_once_with()
        fake_getpass.assert_not_called()
        fake_logger.warning.assert_called_once()

    @patch("pyinfra.connectors.util.logger")
    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_when_sudo_requires_no_password(self, fake_getpass, fake_logger):
        # eg a passwordless sudo user on a host with a broken /etc/hosts
        host = self._make_host()
        execute_command = MagicMock(
            return_value=(1, self._output("sudo: unable to resolve host somehost", "boom")),
        )

        return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute_command)

        assert return_code == 1
        execute_command.assert_called_once_with()
        assert self._probes(host) == [self.PROBE]
        fake_getpass.assert_not_called()
        fake_logger.warning.assert_not_called()

    @patch("pyinfra.connectors.util.getpass", return_value="password")
    def test_retry_with_sudo(self, fake_getpass):
        for line in (
            self.PASSWORD_REQUIRED,
            "sudo-rs: interactive authentication is required",
            "sudo: interactive authentication is required",
        ):
            with self.subTest(line=line):
                fake_getpass.reset_mock()
                host = self._make_host(line)
                execute = MagicMock(side_effect=[(1, self._output(line)), (0, CommandOutput([]))])

                return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute)

                assert return_code == 0
                assert execute.call_count == 2
                assert self._probes(host) == [self.PROBE]
                fake_getpass.assert_called_once()
                assert host.connector_data["prompted_sudo_password"] == "password"

    @patch("pyinfra.connectors.util.getpass", return_value="secret")
    def test_retry_on_translated_password_required(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        execute_command = MagicMock(
            side_effect=[
                (1, self._output("sudo: Ein Passwort ist notwendig")),
                (0, CommandOutput([])),
            ]
        )

        return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute_command)

        assert return_code == 0
        assert execute_command.call_count == 2
        assert self._probes(host) == [self.PROBE]
        fake_getpass.assert_called_once()
        assert host.connector_data["prompted_sudo_password"] == "secret"

    @patch("pyinfra.connectors.util.getpass", return_value="secret")
    def test_probe_uses_sudo_user(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        execute_command = MagicMock(
            side_effect=[
                (1, self._output(self.PASSWORD_REQUIRED)),
                (0, CommandOutput([])),
            ]
        )

        execute_command_with_sudo_retry(
            host, {"_sudo": True, "_sudo_user": "root; id"}, execute_command
        )

        assert self._probes(host) == ["env LC_ALL=C sudo -n -u 'root; id' true || true"]

    @patch("pyinfra.connectors.util.getpass")
    def test_retry_on_incorrect_password_attempt(self, fake_getpass):
        fake_getpass.side_effect = ["wrong", "correct"]
        host = self._make_host(self.PASSWORD_REQUIRED)

        execute_command = MagicMock(
            side_effect=[
                (1, self._output(self.PASSWORD_REQUIRED)),
                (1, self._output(self.INCORRECT_PASSWORD)),
                (0, CommandOutput([])),
            ]
        )

        return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute_command)
        assert return_code == 0
        assert fake_getpass.call_count == 2
        assert host.connector_data["prompted_sudo_password"] == "correct"
        assert execute_command.call_count == 3
        assert self._probes(host) == [self.PROBE]

    @patch("pyinfra.connectors.util.getpass")
    def test_retry_on_incorrect_password_attempt_translated(self, fake_getpass):
        fake_getpass.side_effect = ["wrong", "correct"]
        host = self._make_host(self.PASSWORD_REQUIRED)

        # The askpass script reports the wrong password in English, sudo in the remote locale
        execute_command = MagicMock(
            side_effect=[
                (1, self._output("sudo: Ein Passwort ist notwendig")),
                (
                    1,
                    self._output(
                        self.INCORRECT_PASSWORD,
                        "sudo: Es wurde kein Passwort angegeben",
                        "sudo: 1 Fehlversuch bei der Passwort-Eingabe",
                    ),
                ),
                (0, CommandOutput([])),
            ]
        )

        return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute_command)
        assert return_code == 0
        assert fake_getpass.call_count == 2
        assert host.connector_data["prompted_sudo_password"] == "correct"
        assert execute_command.call_count == 3

    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_on_failure_with_prompted_password(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        host.connector_data["prompted_sudo_password"] = "correct"
        execute_command = MagicMock(
            return_value=(1, self._output("sudo: unable to resolve host somehost", "boom")),
        )

        return_code, _ = execute_command_with_sudo_retry(host, {"_sudo": True}, execute_command)

        assert return_code == 1
        execute_command.assert_called_once_with()
        assert self._probes(host) == []
        fake_getpass.assert_not_called()

    @patch("pyinfra.connectors.util.getpass", return_value="wrong")
    def test_max_attempts_exhausted(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        fail_output = self._output(self.INCORRECT_PASSWORD)
        execute_command = MagicMock(
            side_effect=[(1, self._output(self.PASSWORD_REQUIRED))] + [(1, fail_output)] * 3,
        )

        return_code, output = execute_command_with_sudo_retry(
            host, {"_sudo": True}, execute_command
        )
        assert return_code == 1
        assert output == fail_output
        assert fake_getpass.call_count == 3
        assert execute_command.call_count == 4

    @patch("pyinfra.connectors.util.getpass")
    def test_no_retry_with_explicit_sudo_password(self, fake_getpass):
        host = self._make_host(self.PASSWORD_REQUIRED)
        fail_output = self._output(self.INCORRECT_PASSWORD)
        execute_command = MagicMock(return_value=(1, fail_output))

        return_code, output = execute_command_with_sudo_retry(
            host, {"_sudo": True, "_sudo_password": "wrongpassword"}, execute_command
        )
        assert return_code == 1
        assert output == fail_output
        execute_command.assert_called_once_with()
        assert self._probes(host) == []
        fake_getpass.assert_not_called()

    @patch("pyinfra.connectors.util.getpass", return_value="correct")
    def test_retry_when_use_sudo_password_prompted_wrong(self, fake_getpass):
        state = State(make_inventory(hosts=("somehost",)), Config(USE_SUDO_PASSWORD=True))
        host = state.inventory.get_host("somehost")
        host.init(state)
        host.run_shell_command = MagicMock(  # type: ignore[method-assign]
            return_value=(True, CommandOutput([OutputLine("stdout", "/tmp/askpass-XYZ")])),
        )
        host.connector_data["prompted_sudo_password"] = "wrong"

        commands_generated = []
        fail_output = CommandOutput([OutputLine("stderr", "sudo: 1 incorrect password attempt")])
        outcomes = [(1, fail_output), (0, CommandOutput([]))]

        arguments = {"_sudo": True}

        def execute_command():
            cmd = make_unix_command_for_host(state, host, "uptime", **arguments)
            commands_generated.append(cmd.get_raw_value())
            return outcomes.pop(0)

        return_code, _ = execute_command_with_sudo_retry(host, arguments, execute_command)
        assert return_code == 0
        assert fake_getpass.call_count == 1
        assert host.connector_data["prompted_sudo_password"] == "correct"
        assert commands_generated == [
            "env SUDO_ASKPASS=/tmp/askpass-XYZ PYINFRA_SUDO_PASSWORD=wrong "
            "sudo -H -A -k sh -c uptime",
            "env SUDO_ASKPASS=/tmp/askpass-XYZ PYINFRA_SUDO_PASSWORD=correct "
            "sudo -H -A -k sh -c uptime",
        ]


class TestRemoveAnySudoAskpassFile(TestCase):
    def test_clears_state_and_runs_rm(self):
        commands = []
        host = MagicMock()
        host.connector_data = {
            "sudo_askpass_path__/tmp": "/tmp/sudo-askpass",
            "su_askpass_path__/tmp": "/tmp/su-askpass",
        }
        host.run_shell_command = lambda cmd: commands.append(cmd.get_raw_value())

        remove_any_sudo_askpass_file(host)

        assert sorted(commands) == [
            "rm -f /tmp/su-askpass /tmp/su-askpass.*.called",
            "rm -f /tmp/sudo-askpass /tmp/sudo-askpass.*.called",
        ]
        assert host.connector_data["sudo_askpass_path__/tmp"] is None
        assert host.connector_data["su_askpass_path__/tmp"] is None

    def test_clears_multiple_temp_dir_variants(self):
        commands = []
        host = MagicMock()
        host.connector_data = {
            "sudo_askpass_path__/tmp": "/tmp/sudo-askpass",
            "sudo_askpass_path__/var/tmp": "/var/tmp/sudo-askpass",
            "su_askpass_path__/dev/shm": "/dev/shm/su-askpass",
        }
        host.run_shell_command = lambda cmd: commands.append(cmd.get_raw_value())

        remove_any_sudo_askpass_file(host)

        assert sorted(commands) == [
            "rm -f /dev/shm/su-askpass /dev/shm/su-askpass.*.called",
            "rm -f /tmp/sudo-askpass /tmp/sudo-askpass.*.called",
            "rm -f /var/tmp/sudo-askpass /var/tmp/sudo-askpass.*.called",
        ]
        assert host.connector_data["sudo_askpass_path__/tmp"] is None
        assert host.connector_data["sudo_askpass_path__/var/tmp"] is None
        assert host.connector_data["su_askpass_path__/dev/shm"] is None

    def test_swallows_errors_and_clears_state(self):
        """
        Regression test for #1645: `host.disconnect()` -> `remove_any_sudo_askpass_file`
        is called after ``server.reboot`` when the SSH session is already dead.
        The remote ``rm`` must fail gracefully and the stored path must still
        be cleared so a reconnect will regenerate a fresh askpass file.
        """
        host = MagicMock()
        host.connector_data = {
            "sudo_askpass_path__/tmp": "/tmp/sudo-askpass",
            "su_askpass_path__/tmp": "/tmp/su-askpass",
        }

        def failing_run(cmd):
            raise Exception("SSH session not active")

        host.run_shell_command = failing_run

        # Must not raise, this is a best-effort cleanup.
        remove_any_sudo_askpass_file(host)

        assert host.connector_data["sudo_askpass_path__/tmp"] is None
        assert host.connector_data["su_askpass_path__/tmp"] is None

    def test_noop_when_no_state(self):
        host = MagicMock()
        host.connector_data = {
            "sudo_askpass_path__/tmp": None,
            "su_askpass_path__/tmp": None,
        }
        host.run_shell_command = MagicMock()

        remove_any_sudo_askpass_file(host)

        host.run_shell_command.assert_not_called()


class TestEnsureAskpassTempDir(TestCase):
    """
    The askpass helper must honour the resolved temp directory (issue #1623):
    operation-level ``_temp_dir`` > ``config.TEMP_DIR`` > ``config.DEFAULT_TEMP_DIR``.
    Per-host defaults for ``_temp_dir`` come through the standard global-argument
    cascade (``host.data._temp_dir``), not via a separate code path here.
    """

    _counter = 0

    @classmethod
    def _next_host(cls):
        cls._counter += 1
        return f"askpass-temp-dir-test-host-{cls._counter}"

    def _make_host(self, config=None):
        name = self._next_host()
        state = State(make_inventory(hosts=(name,)), config or Config())
        host = state.inventory.get_host(name)
        host.init(state)
        return host

    def _captured_script_run(self, host, temp_dir=None, stdout="/some/askpass/path"):
        """
        Call ``_ensure_askpass_set_for_host`` with ``host.run_shell_command``
        patched so we can assert on the remote script text (whose first
        argument to the mkstemp template is the temp directory).
        """
        captured = {}

        def fake_run(command, *args, **kwargs):
            captured["command"] = command
            return (True, CommandOutput([OutputLine("stdout", stdout)]))

        host.run_shell_command = fake_run  # type: ignore[method-assign]
        _ensure_askpass_set_for_host(
            host,
            key="sudo_askpass_path",
            env_var="PYINFRA_SUDO_PASSWORD",
            temp_dir=temp_dir,
        )
        return captured["command"]

    def test_default_temp_dir(self):
        host = self._make_host()
        script = self._captured_script_run(host)
        assert "${TMPDIR:=/tmp}" in script

    def test_config_temp_dir(self):
        host = self._make_host(Config(TEMP_DIR="/var/tmp"))
        script = self._captured_script_run(host)
        assert "${TMPDIR:=/var/tmp}" in script

    def test_op_temp_dir_wins_over_config(self):
        host = self._make_host(Config(TEMP_DIR="/var/tmp"))
        script = self._captured_script_run(host, temp_dir="/dev/shm/pyinfra")
        assert "${TMPDIR:=/dev/shm/pyinfra}" in script

    def test_distinct_temp_dirs_get_distinct_cache_entries(self):
        host = self._make_host()
        first = self._captured_script_run(host, temp_dir="/a", stdout="/a/askpass")
        assert "${TMPDIR:=/a}" in first
        second = self._captured_script_run(host, temp_dir="/b", stdout="/b/askpass")
        assert "${TMPDIR:=/b}" in second
        assert host.connector_data["sudo_askpass_path__/a"] == "/a/askpass"
        assert host.connector_data["sudo_askpass_path__/b"] == "/b/askpass"

    def test_same_temp_dir_reuses_cache(self):
        host = self._make_host()
        calls = {"count": 0}

        def fake_run(command, *args, **kwargs):
            calls["count"] += 1
            return (True, CommandOutput([OutputLine("stdout", "/tmp/askpass-XYZ")]))

        host.run_shell_command = fake_run  # type: ignore[method-assign]

        first = _ensure_askpass_set_for_host(
            host,
            key="sudo_askpass_path",
            env_var="PYINFRA_SUDO_PASSWORD",
            temp_dir="/tmp",
        )
        second = _ensure_askpass_set_for_host(
            host,
            key="sudo_askpass_path",
            env_var="PYINFRA_SUDO_PASSWORD",
            temp_dir="/tmp",
        )

        assert first == second == "/tmp/askpass-XYZ"
        assert calls["count"] == 1

    def test_make_unix_command_for_host_threads_temp_dir(self):
        host = self._make_host()
        host.connector_data["prompted_sudo_password"] = "supersecret"

        captured = {}

        def fake_run(command, *args, **kwargs):
            captured["command"] = command
            return (
                True,
                CommandOutput([OutputLine("stdout", "/op/tmp/pyinfra-askpass-XYZ")]),
            )

        host.run_shell_command = fake_run  # type: ignore[method-assign]

        with patch("pyinfra.connectors.util.make_unix_command") as fake_make:
            fake_make.return_value = "mocked"
            make_unix_command_for_host(
                host.state,
                host,
                "uptime",
                _sudo=True,
                _sudo_password="supersecret",
                _temp_dir="/op/tmp",
            )

        assert "${TMPDIR:=/op/tmp}" in captured["command"]


class TestUseSudoPassword(TestCase):
    """
    With ``config.USE_SUDO_PASSWORD`` (``--use-sudo-password``) set, pyinfra should prompt for the
    sudo password before the first sudo command rather than first trying passwordless sudo
    (issue #1850).
    """

    def _make_host(self, config):
        state = State(make_inventory(hosts=("somehost",)), config)
        host = state.inventory.get_host("somehost")
        host.init(state)
        host.run_shell_command = MagicMock(  # type: ignore[method-assign]
            return_value=(True, CommandOutput([OutputLine("stdout", "/tmp/askpass-XYZ")])),
        )
        return host

    @patch("pyinfra.connectors.util.getpass", return_value="supersecret")
    def test_prompts_before_first_sudo_command(self, fake_getpass):
        host = self._make_host(Config(USE_SUDO_PASSWORD=True))

        command = make_unix_command_for_host(host.state, host, "uptime", _sudo=True)
        assert command.get_raw_value() == (
            "env SUDO_ASKPASS=/tmp/askpass-XYZ PYINFRA_SUDO_PASSWORD=supersecret "
            "sudo -H -A -k sh -c uptime"
        )

        # The prompted password is reused for later commands
        make_unix_command_for_host(host.state, host, "uptime", _sudo=True)
        fake_getpass.assert_called_once()

    @patch("pyinfra.connectors.util.getpass")
    def test_no_prompt_when_password_given(self, fake_getpass):
        host = self._make_host(Config(USE_SUDO_PASSWORD=True, SUDO_PASSWORD="configured"))

        command = make_unix_command_for_host(
            host.state, host, "uptime", _sudo=True, _sudo_password="configured"
        )
        assert "sudo -H -A -k" in command.get_raw_value()
        fake_getpass.assert_not_called()

    @patch("pyinfra.connectors.util.getpass")
    def test_no_prompt_without_use_sudo_password(self, fake_getpass):
        host = self._make_host(Config())

        command = make_unix_command_for_host(host.state, host, "uptime", _sudo=True)
        assert command.get_raw_value() == "sudo -H -n sh -c uptime"
        fake_getpass.assert_not_called()


class TestCopyStreamToSink(IsolatedAsyncioTestCase):
    async def test_handles_partial_writes(self):
        payload = b"x" * 200_000

        class ShortWriteSink:
            def __init__(self):
                self.buffer = bytearray()

            def write(self, data):
                chunk = data[:4096]
                self.buffer.extend(chunk)
                return len(chunk)

        sink = ShortWriteSink()
        reader = mock.AsyncMock()
        reader.read.side_effect = [payload, b""]
        await copy_stream_to_sink(reader, sink)
        assert bytes(sink.buffer) == payload

    async def test_fails_on_no_progress(self):
        class StalledSink:
            def write(self, data):
                return 0

        with self.assertRaises(PyinfraError):
            await copy_stream_to_sink(FakeReader([b"payload"]), StalledSink())

    async def test_fails_on_non_blocking_no_write(self):
        class WouldBlockSink:
            def write(self, data):
                return None

        with self.assertRaises(PyinfraError):
            await copy_stream_to_sink(FakeReader([b"payload"]), WouldBlockSink())


class TestReadOutputBuffers(IsolatedAsyncioTestCase):
    async def test_defaults(self):
        # Third-party connectors call this with just the buffers (issue #1303),
        # so timeout, print_output and print_prefix must be optional.
        output = await read_output_buffers(FakeReader([b"hello\n"]), FakeReader())
        assert output.stdout_lines == ["hello"]
        assert output.stderr_lines == []

    async def test_stderr(self):
        output = await read_output_buffers(FakeReader(), FakeReader([b"oops\n"]))
        assert output.stdout_lines == []
        assert output.stderr_lines == ["oops"]
