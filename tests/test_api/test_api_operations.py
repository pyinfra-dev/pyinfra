from collections import defaultdict
from importlib import import_module
from inspect import getclosurevars
from io import BytesIO, RawIOBase, StringIO
from os import makedirs, path
from pkgutil import walk_packages
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, mock_open, patch
import logging
import time

import jinja2

import pyinfra
from pyinfra import operations
from pyinfra.api import (
    BaseStateCallback,
    Config,
    FileDownloadCommand,
    FileUploadCommand,
    OperationError,
    OperationValueError,
    State,
    StringCommand,
)
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.exceptions import ArgumentTypeError, PyinfraError
from pyinfra.api.operation import OperationMeta, add_op, operation
from pyinfra.api.operations import run_ops
from pyinfra.api.state import StateOperationMeta, StateStage
from pyinfra.connectors.util import CommandOutput, OutputLine
from pyinfra.context import ctx_config, ctx_host, ctx_state
from pyinfra.facts.server import Hostname, LinuxName, Which
from pyinfra.operations import files, python, server
from pyinfra.operations.util import all_fact, any_fact

from ..paramiko_util import FakeBuffer, FakeChannel, PatchSSHTestCase
from ..util import make_inventory


class TestOperationMeta(TestCase):
    def test_operation_meta_repr_no_change(self):
        op_meta = OperationMeta("hash", False)
        assert repr(op_meta) == "OperationMeta(executed=False, maybeChange=False, hash=hash)"

    def test_operation_meta_repr_changes(self):
        op_meta = OperationMeta("hash", True)
        assert repr(op_meta) == "OperationMeta(executed=False, maybeChange=True, hash=hash)"


class TestPasswordArguments(TestCase):
    def test_passwords_are_not_displayed(self):
        displayed = []
        for module in walk_packages(operations.__path__, "pyinfra.operations."):
            for name, op in vars(import_module(module.name)).items():
                if hasattr(op, "_inner"):
                    args = getclosurevars(op).nonlocals["named_parameters"]
                    displayed += [f"{name}({arg})" for arg in args if arg.endswith("password")]
        assert displayed == []


class TestOperationsApi(PatchSSHTestCase):
    def test_temp_directory_fact_ignores_privilege_escalation(self):
        @operation()
        def show_temp_path():
            yield StringCommand(pyinfra.host.get_temp_filename("dest", hash_filename=False))

        for check_for_changes in (True, False):
            with self.subTest(check_for_changes=check_for_changes):
                inventory = make_inventory(hosts=("somehost",))
                state = State(inventory, Config(SUDO=True), check_for_changes=check_for_changes)
                inventory.get_host("somehost")._get_temp_directory.cache.clear()
                connect_all(state)

                with patch(
                    "pyinfra.connectors.ssh.SSHConnector.run_shell_command",
                    return_value=(True, CommandOutput([OutputLine("stdout", "/tmp")])),
                ) as fake_run_command:
                    add_op(state, show_temp_path, _su_user="someuser")
                    run_ops(state)

                tmp_dir_calls = [
                    call
                    for call in fake_run_command.call_args_list
                    if "TMPDIR" in str(call.args[0])
                ]
                assert len(tmp_dir_calls) == 1
                assert {
                    key: tmp_dir_calls[0].kwargs[key]
                    for key in ("_sudo", "_su_user", "_doas", "_dzdo")
                } == {"_sudo": False, "_su_user": None, "_doas": False, "_dzdo": False}

                assert any(
                    str(call.args[0]) == "/tmp/pyinfra-dest"
                    and call.kwargs["_sudo"] is True
                    and call.kwargs["_su_user"] == "someuser"
                    for call in fake_run_command.call_args_list
                )

    def test_callable_conditions_remain_supported(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)
        host = inventory.get_host("somehost")
        with (
            patch.object(host, "get_fact", return_value="/bin/tool") as get_fact,
            patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as run_command,
        ):
            run_command.return_value = (True, FakeBuffer("", FakeChannel(0)))
            first = add_op(state, server.shell, "echo first")[host]
            for condition in (
                None,
                [],
                lambda: True,
                MagicMock(return_value=True),
                first.did_change,
                lambda: bool(pyinfra.host.get_fact(Which, "tool")),
                [lambda: True, lambda: False],
            ):
                add_op(state, server.shell, "echo test", _if=condition)
            get_fact.assert_not_called()
            run_ops(state)
        assert run_command.call_count == 7
        get_fact.assert_called_once_with(Which, "tool")

    def test_bare_fact_conditions_rejected_before_registration(self):
        for fact in (Hostname, LinuxName):
            for condition in (fact, [fact], [lambda: True, fact]):
                for source in ("operation", "deploy", "host"):
                    with self.subTest(fact=fact, condition=condition, source=source):
                        inventory = make_inventory(hosts=("somehost",))
                        state = State(inventory, Config())
                        state.current_stage = StateStage.Prepare
                        host = inventory.get_host("somehost")
                        kwargs = {}
                        if source == "operation":
                            kwargs["_if"] = condition
                        elif source == "deploy":
                            host.current_deploy_kwargs = {"_if": condition}
                        else:
                            host.data._if = condition
                        with patch.object(host, "run_shell_command") as run_command:
                            with self.assertRaisesRegex(
                                ArgumentTypeError, "any_fact.*all_fact.*lambda"
                            ):
                                add_op(state, server.shell, "echo test", host=host, **kwargs)
                        assert not state.op_meta
                        assert not state.ops[host]
                        run_command.assert_not_called()

    def test_fact_conditions_execute_with_current_host(self):
        for factory in (any_fact, all_fact):
            for as_list in (False, True):
                for check_for_changes in (False, True):
                    with self.subTest(factory=factory, as_list=as_list, check=check_for_changes):
                        condition = factory(Hostname, LinuxName)
                        inventory = make_inventory()
                        state = State(inventory, Config(), check_for_changes=check_for_changes)
                        state.current_stage = StateStage.Prepare
                        connect_all(state)
                        somehost = inventory.get_host("somehost")
                        anotherhost = inventory.get_host("anotherhost")
                        with (
                            patch.object(somehost, "get_fact", return_value=None) as false_fact,
                            patch.object(
                                anotherhost, "get_fact", return_value="Linux"
                            ) as true_fact,
                            patch(
                                "pyinfra.connectors.ssh.SSHConnector.run_shell_command"
                            ) as run_command,
                        ):
                            run_command.return_value = (True, FakeBuffer("", FakeChannel(0)))
                            results = add_op(
                                state,
                                server.shell,
                                "echo test",
                                _if=[condition] if as_list else condition,
                            )
                            false_fact.assert_not_called()
                            true_fact.assert_not_called()
                            run_ops(state)
                        assert run_command.call_count == 1
                        assert results[somehost].did_change() is False
                        assert results[anotherhost].did_change() is True

    def test_template_config_captured_for_lazy_api_execution(self):
        inventory = make_inventory()
        state = State(inventory, Config(JINJA_GLOBALS={"value": "scheduled"}))
        state.current_stage = StateStage.Prepare
        connect_all(state)
        try:
            with ctx_config.use(None):
                add_op(
                    state,
                    files.template,
                    src=StringIO("{{ value }}"),
                    dest="/jinja-api",
                    create_remote_dir=False,
                )
            state.config.JINJA_GLOBALS = {"value": "later"}
            previous_config = ctx_config.get()
            run_ops(state)
            assert ctx_config.get() is previous_config
            for host in inventory:
                assert state.results[host].success_ops == 1
                commands = state.ops[host][state.get_op_order()[0]].operation_meta._commands
                uploads = [
                    command for command in commands if isinstance(command, FileUploadCommand)
                ]
                assert len(uploads) == 1
                uploads[0].src.seek(0)
                assert uploads[0].src.read() == "scheduled"
        finally:
            disconnect_all(state)

    def test_op(self):
        inventory = make_inventory()
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        state.add_callback_handler(BaseStateCallback())

        # Enable printing on this test to catch any exceptions in the formatting
        state.print_output = True
        state.print_input = True
        state.print_fact_info = True
        state.print_noop_info = True

        connect_all(state)

        add_op(
            state,
            files.file,
            "/var/log/pyinfra.log",
            user="pyinfra",
            group="pyinfra",
            mode="644",
            create_remote_dir=False,
            _sudo=True,
            _sudo_user="test_sudo",
            _su_user="test_su",
            _ignore_errors=True,
            _env={
                "TEST": "what",
            },
        )

        op_order = state.get_op_order()

        # Ensure we have an op
        assert len(op_order) == 1

        first_op_hash = op_order[0]

        # Ensure the op name
        assert state.op_meta[first_op_hash].names == {"files.file"}

        # Ensure the global kwargs (same for both hosts)
        somehost_global_arguments = state.ops[somehost][first_op_hash].global_arguments
        assert somehost_global_arguments["_sudo"] is True
        assert somehost_global_arguments["_sudo_user"] == "test_sudo"
        assert somehost_global_arguments["_su_user"] == "test_su"
        assert somehost_global_arguments["_ignore_errors"] is True

        anotherhost_global_arguments = state.ops[anotherhost][first_op_hash].global_arguments
        assert anotherhost_global_arguments["_sudo"] is True
        assert anotherhost_global_arguments["_sudo_user"] == "test_sudo"
        assert anotherhost_global_arguments["_su_user"] == "test_su"
        assert anotherhost_global_arguments["_ignore_errors"] is True

        # Ensure run ops works
        run_ops(state)

        # Ensure the commands
        assert state.ops[somehost][first_op_hash].operation_meta._commands == [
            StringCommand("touch /var/log/pyinfra.log"),
            StringCommand("chmod 644 /var/log/pyinfra.log"),
            StringCommand("chown pyinfra:pyinfra /var/log/pyinfra.log"),
        ]

        # Ensure ops completed OK
        assert state.results[somehost].success_ops == 1
        assert state.results[somehost].ops == 1
        assert state.results[anotherhost].success_ops == 1
        assert state.results[anotherhost].ops == 1

        # And w/o errors
        assert state.results[somehost].error_ops == 0
        assert state.results[anotherhost].error_ops == 0

        disconnect_all(state)

    def test_op_per_host_data_no_hash_collision(self):
        inventory = make_inventory(
            hosts=(
                ("somehost", {"users": ["user-1"]}),
                ("anotherhost", {"users": ["user-5"]}),
            ),
        )
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        # Call the "same" operation (identical position) with per-host names and
        # arguments - these must not collapse into a single operation hash (#1370).
        for host in inventory:
            for user in host.data.users:
                add_op(
                    state,
                    server.shell,
                    commands=[f"echo {user}"],
                    name=f"Create {user} user",
                    host=host,
                )

        op_order = state.get_op_order()
        assert len(op_order) == 2

        names_by_host = {
            host_name: {
                name for op_hash in state.ops[host] for name in state.op_meta[op_hash].names
            }
            for host_name, host in (("somehost", somehost), ("anotherhost", anotherhost))
        }
        assert names_by_host == {
            "somehost": {"Create user-1 user"},
            "anotherhost": {"Create user-5 user"},
        }

        # Identical operations on both hosts must still share a single hash
        add_op(state, server.shell, commands=["echo same"], host=[somehost, anotherhost])

        shared_op_hash = state.get_op_order()[-1]
        assert shared_op_hash in state.ops[somehost]
        assert shared_op_hash in state.ops[anotherhost]

    def test_op_per_host_args_no_name_no_hash_collision(self):
        inventory = make_inventory(
            hosts=(
                ("somehost", {"users": ["user-1"]}),
                ("anotherhost", {"users": ["user-5"]}),
            ),
        )
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        # Same operation and position with per-host arguments but no explicit
        # name - these must not collapse into a single operation hash (#1370).
        for host in inventory:
            for user in host.data.users:
                add_op(state, server.shell, commands=[f"echo {user}"], host=host)

        op_order = state.get_op_order()
        assert len(op_order) == 2

        somehost_op_hash = next(iter(state.ops[somehost]))
        anotherhost_op_hash = next(iter(state.ops[anotherhost]))
        assert somehost_op_hash != anotherhost_op_hash

        # Both auto-named the same, but the attached arguments are kept separate
        assert state.op_meta[somehost_op_hash].names == {"server.shell"}
        assert state.op_meta[anotherhost_op_hash].names == {"server.shell"}
        assert state.op_meta[somehost_op_hash].args == ["commands=['echo user-1']"]
        assert state.op_meta[anotherhost_op_hash].args == ["commands=['echo user-5']"]

    def test_op_per_host_data_different_execution_kwargs(self):
        inventory = make_inventory()
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        # Distinct operations at the same position with different execution kwargs
        # must not raise - they only shared a hash by accident before #1370.
        add_op(
            state,
            server.shell,
            commands=["echo somehost"],
            name="somehost op",
            _parallel=1,
            host=somehost,
        )
        add_op(
            state,
            server.shell,
            commands=["echo anotherhost"],
            name="anotherhost op",
            _parallel=2,
            host=anotherhost,
        )

        op_order = state.get_op_order()
        assert len(op_order) == 2

        somehost_op_hash = next(iter(state.ops[somehost]))
        anotherhost_op_hash = next(iter(state.ops[anotherhost]))
        assert state.op_meta[somehost_op_hash].global_arguments["_parallel"] == 1
        assert state.op_meta[anotherhost_op_hash].global_arguments["_parallel"] == 2

    def test_template_op_auto_name_does_not_include_data_kwargs(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(
            state,
            files.template,
            StringIO("password={{ password }}"),
            "/etc/config.toml",
            password="!CLEARTEXTPASSWORD",
        )

        [op_hash] = state.get_op_order()
        op_args = state.op_meta[op_hash].args

        assert any(arg.startswith("StringIO(hash=") for arg in op_args)
        assert "/etc/config.toml" in op_args
        assert "password=!CLEARTEXTPASSWORD" not in op_args

        disconnect_all(state)

    def _template_loader_state(self, templates):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        search = path.join(tmp.name, "templates")
        cwd = path.join(tmp.name, "deploy")
        makedirs(search)
        makedirs(cwd)
        for name, content in templates.items():
            with open(path.join(search, name), "w", encoding="utf-8") as f:
                f.write(content)

        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        state.cwd = cwd
        connect_all(state)
        self.addCleanup(disconnect_all, state)
        return state, {"loader": jinja2.FileSystemLoader([search])}

    def test_template_op_custom_loader_searches_by_name(self):
        state, jinja_env_kwargs = self._template_loader_state(
            {"app.conf.j2": "name={{ app_name }}\n"},
        )

        add_op(
            state,
            files.template,
            "app.conf.j2",
            "/etc/app.conf",
            jinja_env_kwargs=jinja_env_kwargs,
            app_name="pyinfra",
        )

        [op_hash] = state.get_op_order()
        assert op_hash in state.ops[state.inventory.get_host("somehost")]

    def test_template_op_custom_loader_error_is_operation_error(self):
        state, jinja_env_kwargs = self._template_loader_state(
            {"broken.j2": "line one\n{{ missing_variable }}\nline three\n"},
        )

        with self.assertRaises(PyinfraError) as context:
            add_op(
                state,
                files.template,
                "broken.j2",
                "/etc/broken.conf",
                jinja_env_kwargs=jinja_env_kwargs,
            )

        assert isinstance(context.exception, OperationError)
        message = str(context.exception)
        assert "Error in template: broken.j2 (L2)" in message
        assert "missing_variable" in message

    def test_template_op_custom_loader_missing_template(self):
        state, jinja_env_kwargs = self._template_loader_state({})

        with self.assertRaises(OperationError) as context:
            add_op(
                state,
                files.template,
                "absent.j2",
                "/etc/absent.conf",
                jinja_env_kwargs=jinja_env_kwargs,
            )

        assert "Template not found: absent.j2" in str(context.exception)

    @patch("pyinfra.api.util.open", mock_open(read_data="test!"), create=True)
    @patch("pyinfra.operations.files.Path.is_file", lambda *args, **kwargs: True)
    def test_file_upload_op(self):
        inventory = make_inventory()

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Test normal
        add_op(
            state,
            files.put,
            name="First op name",
            src="files/file.txt",
            dest="/home/vagrant/file.txt",
        )

        # And with sudo
        add_op(
            state,
            files.put,
            src="files/file.txt",
            dest="/home/vagrant/file.txt",
            _sudo=True,
            _sudo_user="pyinfra",
        )

        # And with su
        add_op(
            state,
            files.put,
            src="files/file.txt",
            dest="/home/vagrant/file.txt",
            _sudo=True,
            _su_user="pyinfra",
        )

        op_order = state.get_op_order()

        # Ensure we have all ops
        assert len(op_order) == 3

        first_op_hash = op_order[0]
        second_op_hash = op_order[1]

        # Ensure first op is the right one
        assert state.op_meta[first_op_hash].names == {"First op name"}

        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        # Ensure second op has sudo/sudo_user
        assert state.ops[somehost][second_op_hash].global_arguments["_sudo"] is True
        assert state.ops[somehost][second_op_hash].global_arguments["_sudo_user"] == "pyinfra"

        # Ensure third has su_user
        assert state.ops[somehost][op_order[2]].global_arguments["_su_user"] == "pyinfra"

        # Check run ops works
        run_ops(state)

        # Ensure first op used the right (upload) command
        assert state.ops[somehost][first_op_hash].operation_meta._commands == [
            StringCommand("mkdir -p /home/vagrant"),
            FileUploadCommand("files/file.txt", "/home/vagrant/file.txt"),
        ]

        # Ensure ops completed OK
        assert state.results[somehost].success_ops == 3
        assert state.results[somehost].ops == 3
        assert state.results[anotherhost].success_ops == 3
        assert state.results[anotherhost].ops == 3

        # And w/o errors
        assert state.results[somehost].error_ops == 0
        assert state.results[anotherhost].error_ops == 0

    def test_file_download_op(self):
        inventory = make_inventory()

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        with patch("pyinfra.operations.files.Path.is_file", lambda *args, **kwargs: True):
            add_op(
                state,
                files.get,
                name="First op name",
                src="/home/vagrant/file.txt",
                dest="files/file.txt",
            )

        op_order = state.get_op_order()

        assert len(op_order) == 1

        first_op_hash = op_order[0]
        assert state.op_meta[first_op_hash].names == {"First op name"}

        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        with patch("pyinfra.api.util.open", mock_open(read_data="test!"), create=True):
            run_ops(state)

        # Ensure first op has the right (upload) command
        assert state.ops[somehost][first_op_hash].operation_meta._commands == [
            FileDownloadCommand("/home/vagrant/file.txt", "files/file.txt"),
        ]

        assert state.results[somehost].success_ops == 1
        assert state.results[somehost].ops == 1
        assert state.results[anotherhost].success_ops == 1
        assert state.results[anotherhost].ops == 1
        assert state.results[somehost].error_ops == 0
        assert state.results[anotherhost].error_ops == 0

    def test_function_call_op(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        is_called = []

        def mocked_function(*args, **kwargs):
            is_called.append(True)
            return None

        # Add op to both hosts
        add_op(state, python.call, mocked_function)

        # Ensure there is one op
        assert len(state.get_op_order()) == 1

        run_ops(state)

        assert is_called

    def test_function_call_op_return_values(self):
        cases = [
            ("none", lambda: None, True, ("Success", True)),
            ("true", lambda: True, True, ("Success", True)),
            ("false", lambda: False, False, ("No changes", False)),
            ("zero", lambda: 0, True, ("Success", True)),
            ("returned_exception", lambda: ValueError("not raised"), True, ("Success", True)),
            ("state_host_none", lambda state, host: None, True, ("Success", True)),
            ("state_host_true", lambda state, host: True, True, ("Success", True)),
            ("state_host_false", lambda state, host: False, False, ("No changes", False)),
        ]
        for label, func, expected_changed, expected_log in cases:
            with self.subTest(case=label):
                inventory = make_inventory(hosts=("somehost",))
                state = State(inventory, Config())
                state.current_stage = StateStage.Prepare
                connect_all(state)
                host = inventory.get_host("somehost")

                status_logs = []

                class StatusHandler(logging.Handler):
                    def emit(self, record):
                        if hasattr(record, "pyinfra_status_text"):
                            status_logs.append(
                                (record.pyinfra_status_text, record.pyinfra_status_changed)
                            )

                handler = StatusHandler()
                pyinfra.logger.addHandler(handler)
                previous_level = pyinfra.logger.level
                pyinfra.logger.setLevel(logging.INFO)
                try:
                    call_meta = add_op(state, python.call, func)[host]
                    followup_called = []
                    add_op(
                        state,
                        python.call,
                        lambda: followup_called.append(True),
                        _if=call_meta.did_change,
                    )
                    run_ops(state)
                finally:
                    pyinfra.logger.removeHandler(handler)
                    pyinfra.logger.setLevel(previous_level)

                assert call_meta.did_succeed() is True
                assert call_meta.did_error() is False
                assert call_meta.did_change() is expected_changed
                assert call_meta.did_not_change() is (not expected_changed)
                assert status_logs[0] == expected_log
                assert bool(followup_called) is expected_changed
                assert state.results[host].error_ops == 0

    def test_function_call_op_exception_still_fails(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)
        host = inventory.get_host("somehost")

        def failing_function():
            raise RuntimeError("boom")

        call_meta = add_op(state, python.call, failing_function)[host]

        with self.assertRaises(PyinfraError):
            run_ops(state)

        assert call_meta.did_succeed() is False
        assert call_meta.did_error() is True
        assert state.results[host].error_ops == 1

    def test_bare_function_command_false_keeps_existing_error_behavior(self):
        from pyinfra.api import FunctionCommand

        @operation()
        def custom_state_host_op():
            yield FunctionCommand(lambda state, host: False, (), {})

        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)
        host = inventory.get_host("somehost")

        op_meta = add_op(state, custom_state_host_op)[host]

        with self.assertRaises(PyinfraError):
            run_ops(state)

        assert op_meta.did_error() is True
        assert state.results[host].error_ops == 1

    def test_function_call_op_timeout(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        timeout = 1

        def mocked_function(*args, **kwargs):
            time.sleep(timeout + 1)

        add_op(state, python.call, mocked_function, _timeout=timeout)

        # Timeout should cause the operation to fail and hosts to be removed
        with self.assertRaises(PyinfraError):
            run_ops(state)

    def test_run_once_serial_op(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Add a run once op
        add_op(state, server.shell, 'echo "hi"', _run_once=True, _serial=True)

        # Ensure it's added to op_order
        assert len(state.get_op_order()) == 1

        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        # Ensure between the two hosts we only run the one op
        assert len(state.ops[somehost]) + len(state.ops[anotherhost]) == 1

        # Check run works
        run_ops(state)

        assert (state.results[somehost].success_ops + state.results[anotherhost].success_ops) == 1

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, files.rsync, "src", "dest", _sudo=True, _sudo_user="root")

        assert len(state.get_op_order()) == 1

        with patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process:
            fake_run_local_process.return_value = 0, []
            run_ops(state)

        fake_run_local_process.assert_called_with(
            (
                "rsync -ax --delete --rsh "
                '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\""'
                " --rsync-path 'sudo -H -n -u root rsync' src vagrant@somehost:dest"
            ),
            print_output=False,
            print_prefix=inventory.get_host("somehost").print_prefix,
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op_with_sudo_password(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        state.print_input = True
        connect_all(state)

        host = inventory.get_host("somehost")
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass"

        add_op(
            state,
            files.rsync,
            "src",
            "dest",
            _sudo=True,
            _sudo_user="root",
            _sudo_password="PASSWORD",
        )

        assert len(state.get_op_order()) == 1

        with (
            patch("pyinfra.connectors.ssh.echo") as fake_echo,
            patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process,
        ):
            fake_run_local_process.return_value = 0, []
            run_ops(state)

        printed_command = fake_echo.call_args.args[0]
        assert "PYINFRA_SUDO_PASSWORD=PASSWORD" not in printed_command
        assert "*MASKED*" in printed_command

        fake_run_local_process.assert_called_with(
            (
                "rsync -ax --delete --rsh "
                '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\""'
                " --rsync-path 'env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass "
                "PYINFRA_SUDO_PASSWORD=PASSWORD sudo -H -A -k -u root rsync' "
                "src vagrant@somehost:dest"
            ),
            print_output=False,
            print_prefix=host.print_prefix,
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op_retries_with_prompted_sudo_password(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        host = inventory.get_host("somehost")
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass"

        add_op(state, files.rsync, "src", "dest", _sudo=True, _sudo_user="root")

        assert len(state.get_op_order()) == 1

        sudo_required_output = CommandOutput([OutputLine("stderr", "sudo: a password is required")])
        with (
            patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process,
            patch("pyinfra.connectors.util.getpass", return_value="PASSWORD"),
            patch.object(
                host, "run_shell_command", return_value=(True, sudo_required_output)
            ) as fake_sudo_probe,
        ):
            fake_run_local_process.side_effect = [
                (1, sudo_required_output),
                (0, CommandOutput([])),
            ]
            run_ops(state)

        assert fake_sudo_probe.call_args.args[0].get_raw_value() == (
            "env LC_ALL=C sudo -n -u root true || true"
        )

        assert fake_run_local_process.call_args_list[0].args[0] == (
            "rsync -ax --delete --rsh "
            '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\""'
            " --rsync-path 'sudo -H -n -u root rsync' src vagrant@somehost:dest"
        )
        assert fake_run_local_process.call_args_list[1].args[0] == (
            "rsync -ax --delete --rsh "
            '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\""'
            " --rsync-path 'env SUDO_ASKPASS=/tmp/pyinfra-sudo-askpass "
            "PYINFRA_SUDO_PASSWORD=PASSWORD sudo -H -A -k -u root rsync' "
            "src vagrant@somehost:dest"
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op_with_strict_host_key_checking_disabled(self):
        inventory = make_inventory(hosts=(("somehost", {"ssh_strict_host_key_checking": "no"}),))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, files.rsync, "src", "dest", _sudo=True, _sudo_user="root")

        assert len(state.get_op_order()) == 1

        with patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process:
            fake_run_local_process.return_value = 0, []
            run_ops(state)

        fake_run_local_process.assert_called_with(
            (
                "rsync -ax --delete --rsh "
                '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=no\\""'
                " --rsync-path 'sudo -H -n -u root rsync' src vagrant@somehost:dest"
            ),
            print_output=False,
            print_prefix=inventory.get_host("somehost").print_prefix,
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op_with_strict_host_key_checking_disabled_and_custom_config_file(self):
        inventory = make_inventory(
            hosts=(
                (
                    "somehost",
                    {
                        "ssh_strict_host_key_checking": "no",
                        "ssh_config_file": "/home/me/ssh_test_config",
                    },
                ),
            )
        )
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, files.rsync, "src", "dest", _sudo=True, _sudo_user="root")

        assert len(state.get_op_order()) == 1

        with patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process:
            fake_run_local_process.return_value = 0, []
            run_ops(state)

        fake_run_local_process.assert_called_with(
            (
                "rsync -ax --delete --rsh "
                '"ssh -o BatchMode=yes '
                '-o \\"StrictHostKeyChecking=no\\" -F /home/me/ssh_test_config"'
                " --rsync-path 'sudo -H -n -u root rsync' src vagrant@somehost:dest"
            ),
            print_output=False,
            print_prefix=inventory.get_host("somehost").print_prefix,
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    def test_rsync_op_with_sanitized_custom_config_file(self):
        inventory = make_inventory(
            hosts=(("somehost", {"ssh_config_file": "/home/me/ssh_test_config && echo hi"}),)
        )
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, files.rsync, "src", "dest", _sudo=True, _sudo_user="root")

        assert len(state.get_op_order()) == 1

        with patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process:
            fake_run_local_process.return_value = 0, []
            run_ops(state)

        fake_run_local_process.assert_called_with(
            (
                "rsync -ax --delete --rsh "
                '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\" '
                "-F '/home/me/ssh_test_config && echo hi'\""
                " --rsync-path 'sudo -H -n -u root rsync' src vagrant@somehost:dest"
            ),
            print_output=False,
            print_prefix=inventory.get_host("somehost").print_prefix,
        )

    @patch("pyinfra.connectors.ssh.SSHConnector.check_can_rsync", lambda _: True)
    @patch("pyinfra.connectors.ssh.get_private_key", lambda *args, **kwargs: None)
    def test_rsync_op_with_agent_or_default_keys_disabled(self):
        for data, expected_flags in (
            ({"ssh_allow_agent": False}, "-o IdentityAgent=none"),
            ({"ssh_look_for_keys": False}, "-o IdentityFile=none"),
            (
                {"ssh_allow_agent": False, "ssh_look_for_keys": False, "ssh_key": "testkey"},
                "-i testkey -o IdentityAgent=none -o IdentityFile=none",
            ),
        ):
            with self.subTest(data=data):
                inventory = make_inventory(hosts=(("somehost", data),))
                state = State(inventory, Config())
                state.current_stage = StateStage.Prepare
                connect_all(state)

                add_op(state, files.rsync, "src", "dest")

                with patch("pyinfra.connectors.ssh.run_local_process") as fake_run_local_process:
                    fake_run_local_process.return_value = 0, []
                    run_ops(state)

                assert fake_run_local_process.call_args.args[0] == (
                    "rsync -ax --delete --rsh "
                    '"ssh -o BatchMode=yes -o \\"StrictHostKeyChecking=accept-new\\" '
                    f'{expected_flags}"'
                    " --rsync-path rsync src vagrant@somehost:dest"
                )

    def test_rsync_op_failure(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        with patch("pyinfra.connectors.ssh.which", lambda x: None):
            with self.assertRaises(OperationError) as context:
                add_op(state, files.rsync, "src", "dest")

        assert context.exception.args[0] == "The `rsync` binary is not available on this system."

    def test_op_cannot_change_execution_kwargs(self):
        inventory = make_inventory()

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        class NoSetDefaultDict(defaultdict):
            def setdefault(self, key, _):
                return self[key]

        op_meta_item = StateOperationMeta(tuple())
        op_meta_item.global_arguments = {"_serial": True}
        state.op_meta = NoSetDefaultDict(lambda: op_meta_item)

        connect_all(state)

        with self.assertRaises(OperationValueError) as context:
            add_op(state, files.file, "/var/log/pyinfra.log", _serial=False)

        assert context.exception.args[0] == "Cannot have different values for `_serial`."


class TestNestedOperationsApi(PatchSSHTestCase):
    def test_nested_op_api(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        connect_all(state)

        somehost = inventory.get_host("somehost")

        pyinfra.is_cli = True

        with ctx_state.use(state):
            with ctx_host.use(somehost):
                try:
                    outer_result = server.shell(commands="echo outer")
                    assert outer_result._combined_output is None

                    def callback():
                        inner_result = server.shell(commands="echo inner")
                        assert inner_result._combined_output is not None

                    python.call(function=callback)

                    assert len(state.get_op_order()) == 2

                    run_ops(state)

                    assert len(state.get_op_order()) == 3
                    assert state.results[somehost].success_ops == 3
                    assert outer_result._combined_output is not None

                    disconnect_all(state)
                finally:
                    pyinfra.is_cli = False

    def test_nested_op_serial_multiple_hosts(self):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        connect_all(state)

        pyinfra.is_cli = True

        def callback():
            server.shell(commands="echo inner")

        try:
            with ctx_state.use(state):
                for host in inventory:
                    with ctx_host.use(host):
                        python.call(function=callback)

                run_ops(state, serial=True)
        finally:
            pyinfra.is_cli = False

        for host in inventory:
            assert state.results[host].success_ops == 2
            assert state.results[host].error_ops == 0

        disconnect_all(state)

    def test_nested_function_call_return_false_reports_no_change(self):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        somehost = inventory.get_host("somehost")
        pyinfra.is_cli = True
        inner_meta = []

        def inner_callback():
            return False

        def outer_callback():
            inner_meta.append(python.call(function=inner_callback))
            return True

        try:
            with ctx_state.use(state):
                with ctx_host.use(somehost):
                    outer_meta = python.call(function=outer_callback)

            run_ops(state)
        finally:
            pyinfra.is_cli = False
            disconnect_all(state)

        assert len(inner_meta) == 1
        assert inner_meta[0].did_succeed() is True
        assert inner_meta[0].did_change() is False
        assert inner_meta[0].did_not_change() is True
        assert outer_meta.did_succeed() is True
        assert outer_meta.did_change() is True
        assert state.results[somehost].error_ops == 0
        assert state.results[somehost].success_ops == 2

    def test_nested_op_failure_propagates_to_host(self):
        """
        Test that when an operation inside python.call fails,
        the host is properly marked as failed.
        Regression test for issue #1190.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        somehost = inventory.get_host("somehost")
        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                with ctx_host.use(somehost):

                    def callback_with_failing_op():
                        server.shell(commands="/bin/false")

                    python.call(function=callback_with_failing_op)

            with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
                fake_channel = FakeChannel(1)
                fake_run_command.return_value = (False, FakeBuffer("", fake_channel))

                with self.assertRaises(PyinfraError) as e:
                    run_ops(state)

                self.assertEqual(e.exception.args[0], "No hosts remaining!")

            # Verify the host was marked as failed
            self.assertIn(somehost, state.failed_hosts)
            # Verify error_ops was incremented
            self.assertEqual(state.results[somehost].error_ops, 2)  # 1xcallbcak, 1xnested op
            self.assertEqual(state.results[somehost].success_ops, 0)
        finally:
            pyinfra.is_cli = False
            disconnect_all(state)

    def test_nested_op_failure_with_ignore_errors(self):
        """
        Test that _ignore_errors=True on python.call properly ignores
        errors from nested operations.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        somehost = inventory.get_host("somehost")
        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                with ctx_host.use(somehost):

                    def callback_with_failing_op():
                        server.shell(commands="/bin/false")

                    python.call(function=callback_with_failing_op, _ignore_errors=True)

            with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
                fake_channel = FakeChannel(1)
                fake_run_command.return_value = (False, FakeBuffer("", fake_channel))

                # Should NOT raise - error is ignored
                run_ops(state)

            # Host should NOT be in failed_hosts
            self.assertNotIn(somehost, state.failed_hosts)
            # Error should be tracked as ignored
            self.assertEqual(state.results[somehost].ignored_error_ops, 1)
            self.assertEqual(state.results[somehost].success_ops, 0)
        finally:
            pyinfra.is_cli = False
            disconnect_all(state)

    def test_nested_op_partial_failure(self):
        """
        Test that when a callback has multiple operations and one fails,
        the failure is properly tracked.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        somehost = inventory.get_host("somehost")
        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                with ctx_host.use(somehost):

                    def callback_with_multiple_ops():
                        server.shell(commands="echo success1")
                        server.shell(commands="/bin/false")  # This one fails
                        server.shell(commands="echo success2")

                    python.call(function=callback_with_multiple_ops)

            call_count = 0

            def side_effect(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 2:  # Second command fails
                    return (False, FakeBuffer("", FakeChannel(1)))
                return (True, FakeBuffer("output", FakeChannel(0)))

            with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
                fake_run_command.side_effect = side_effect

                with self.assertRaises(PyinfraError):
                    run_ops(state)

            # Host should be marked as failed
            self.assertIn(somehost, state.failed_hosts)
            # Should have 1 success before failure, then 1 error
            self.assertEqual(state.results[somehost].success_ops, 1)
            self.assertEqual(state.results[somehost].error_ops, 2)
        finally:
            pyinfra.is_cli = False
            disconnect_all(state)

    def test_deeply_nested_op_failure(self):
        """
        Test that failures in deeply nested operations (callbacks within callbacks)
        are properly propagated.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        somehost = inventory.get_host("somehost")
        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                with ctx_host.use(somehost):

                    def inner_callback():
                        server.shell(commands="/bin/false")

                    def outer_callback():
                        server.shell(commands="echo outer")
                        python.call(function=inner_callback)

                    python.call(function=outer_callback)

            call_count = 0

            def side_effect(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 2:  # Inner shell fails
                    return (False, FakeBuffer("", FakeChannel(1)))
                return (True, FakeBuffer("output", FakeChannel(0)))

            with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
                fake_run_command.side_effect = side_effect

                with self.assertRaises(PyinfraError):
                    run_ops(state)

            # Host should be marked as failed
            self.assertIn(somehost, state.failed_hosts)
            self.assertGreater(state.results[somehost].error_ops, 0)
        finally:
            pyinfra.is_cli = False
            disconnect_all(state)


class TestOperationFailures(PatchSSHTestCase):
    def test_full_op_fail(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, server.shell, 'echo "hi"')

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
            fake_channel = FakeChannel(1)
            fake_run_command.return_value = (
                False,
                FakeBuffer("", fake_channel),
            )

            with self.assertRaises(PyinfraError) as e:
                run_ops(state)

            assert e.exception.args[0] == "No hosts remaining!"

            somehost = inventory.get_host("somehost")

            # Ensure the op was not flagged as success
            assert state.results[somehost].success_ops == 0
            # And was flagged asn an error
            assert state.results[somehost].error_ops == 1

    def test_ignore_errors_op_fail(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(state, server.shell, 'echo "hi"', _ignore_errors=True)

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
            fake_channel = FakeChannel(1)
            fake_run_command.return_value = (
                False,
                FakeBuffer("", fake_channel),
            )

            # This should run OK
            run_ops(state)

        somehost = inventory.get_host("somehost")

        # Ensure the op was added to results
        assert state.results[somehost].ops == 1
        assert state.results[somehost].ignored_error_ops == 1
        # But not as a success
        assert state.results[somehost].success_ops == 0


class TestOperationOrdering(PatchSSHTestCase):
    # In CLI mode, pyinfra uses *line numbers* to order operations as defined by
    # the user. This makes reasoning about user-written deploys simple and easy
    # to understand.
    def test_cli_op_line_numbers(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        state.current_deploy_filename = __file__

        pyinfra.is_cli = True

        with ctx_state.use(state):
            # Add op to both hosts
            for name in ("anotherhost", "somehost"):
                with ctx_host.use(inventory.get_host(name)):
                    server.shell("echo hi")  # note this is called twice but on *the same line*

            # Add op to just the second host - using the context modules such that
            # it replicates a deploy file.
            ctx_host.set(inventory.get_host("anotherhost"))
            first_context_hash = server.user("anotherhost_user")._hash

            # Add op to just the first host - using the context modules such that
            # it replicates a deploy file.
            ctx_host.set(inventory.get_host("somehost"))
            second_context_hash = server.user("somehost_user")._hash

            ctx_state.reset()
            ctx_host.reset()

            pyinfra.is_cli = False

            print(state.ops)
            # Ensure there are two ops
            op_order = state.get_op_order()
            assert len(op_order) == 3

            # And that the two ops above were called in the expected order
            assert op_order[1] == first_context_hash
            assert op_order[2] == second_context_hash

            # Ensure somehost has two ops and anotherhost only has the one
            assert len(state.ops[inventory.get_host("somehost")]) == 2
            assert len(state.ops[inventory.get_host("anotherhost")]) == 2

    # Operations called in a plain loop share the same stack position, so their
    # hash must come from the name & arguments - otherwise per-host data makes
    # different operations collapse into one (#1370).
    def test_cli_op_loop_per_host_data_no_hash_collision(self):
        inventory = make_inventory(
            hosts=(
                ("somehost", {"users": ["user-1", "user-2"]}),
                ("anotherhost", {"users": ["user-5"]}),
            ),
        )
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        state.current_deploy_filename = __file__

        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                for name in ("somehost", "anotherhost"):
                    host = inventory.get_host(name)
                    with ctx_host.use(host):
                        for user in host.data.users:
                            server.shell(  # called on *the same line* for every host/user
                                name=f"Create {user} user",
                                commands=[f"echo {user}"],
                            )
        finally:
            ctx_state.reset()
            ctx_host.reset()
            pyinfra.is_cli = False

        op_order = state.get_op_order()
        assert len(op_order) == 3

        names_by_host = {
            host_name: {
                name for op_hash in state.ops[host] for name in state.op_meta[op_hash].names
            }
            for host_name, host in (("somehost", somehost), ("anotherhost", anotherhost))
        }
        assert names_by_host == {
            "somehost": {"Create user-1 user", "Create user-2 user"},
            "anotherhost": {"Create user-5 user"},
        }

    # Identical operations called in a loop (same position, same name & arguments)
    # must still be deduplicated by appending a counter to the hash.
    def test_cli_op_loop_identical_ops_dedupe(self):
        inventory = make_inventory(hosts=("somehost",))

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        state.current_deploy_filename = __file__

        pyinfra.is_cli = True

        try:
            with ctx_state.use(state):
                with ctx_host.use(inventory.get_host("somehost")):
                    for _ in range(3):
                        server.shell(commands=["echo same"])  # called on *the same line*
        finally:
            ctx_state.reset()
            ctx_host.reset()
            pyinfra.is_cli = False

        op_order = state.get_op_order()
        assert len(op_order) == 3
        assert op_order[1] == f"{op_order[0]}-0"
        assert op_order[2] == f"{op_order[0]}-0-1"

    # In API mode, pyinfra *overrides* the line numbers such that whenever an
    # operation or deploy is added it is simply appended. This makes sense as
    # the user writing the API calls has full control over execution order.
    def test_api_op_line_numbers(self):
        inventory = make_inventory()
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        another_host = inventory.get_host("anotherhost")

        def add_another_op():
            return add_op(state, server.shell, "echo second-op")[another_host]._hash

        first_op_hash = add_op(state, server.shell, "echo first-op")[another_host]._hash
        second_op_hash = add_another_op()  # note `add_op` will be called on an earlier line

        op_order = state.get_op_order()
        assert len(op_order) == 2

        assert op_order[0] == first_op_hash
        assert op_order[1] == second_op_hash


class TestOperationRetry(PatchSSHTestCase):
    """
    Tests for the retry functionality in operations.
    """

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_basic_retry_behavior(self, fake_run_command):
        """
        Test that operations retry the correct number of times on failure.
        """
        # Create inventory with just one host to simplify testing
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Add operation with retry settings
        add_op(
            state,
            server.shell,
            'echo "testing retries"',
            _retries=2,
            _retry_delay=0.1,  # Use small delay for tests
        )

        # Track how many times run_shell_command was called
        call_count = 0

        # First call fails, second succeeds
        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First call fails
                fake_channel = FakeChannel(1)
                return (False, FakeBuffer("", fake_channel))
            else:
                # Second call succeeds
                fake_channel = FakeChannel(0)
                return (True, FakeBuffer("success", fake_channel))

        fake_run_command.side_effect = side_effect

        # Run the operation
        run_ops(state)

        # Check that run_shell_command was called twice (original + 1 retry)
        self.assertEqual(call_count, 2)

        # Verify results
        somehost = inventory.get_host("somehost")

        # Operation should be successful (because the retry succeeded)
        self.assertEqual(state.results[somehost].success_ops, 1)
        self.assertEqual(state.results[somehost].error_ops, 0)

        # Get the operation hash
        op_hash = state.get_op_order()[0]

        # Check retry info in OperationMeta
        op_meta = state.ops[somehost][op_hash].operation_meta
        self.assertEqual(op_meta.retry_attempts, 1)
        self.assertEqual(op_meta.max_retries, 2)
        self.assertTrue(op_meta.was_retried)
        self.assertTrue(op_meta.retry_succeeded)

    @patch("time.sleep")
    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_retry_preserves_initial_stdin_position(self, fake_run_command, fake_sleep):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        stdin = BytesIO(b"headerpayload")
        stdin.seek(len(b"header"))
        add_op(
            state,
            server.shell,
            "cat > /dest",
            _stdin=stdin,
            _retries=1,
            _retry_delay=0,
        )

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(kwargs["_stdin"].read())
            channel = FakeChannel(1 if len(attempts) == 1 else 0)
            return len(attempts) > 1, FakeBuffer("", channel)

        fake_run_command.side_effect = execute
        run_ops(state)

        assert attempts == [b"payload", b"payload"]

    @patch("time.sleep")
    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_retry_preserves_initial_stdout_position(self, fake_run_command, fake_sleep):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        with TemporaryDirectory() as directory:
            destination = path.join(directory, "output")
            with open(destination, "wb") as handle:
                handle.write(b"prefix")

            # An append-mode file has its initial position at the end of the prefix: a retry
            # must truncate back to there, not to the start of the file.
            with open(destination, "ab") as sink:
                add_op(
                    state,
                    server.shell,
                    "cat /src",
                    _stdout=sink,
                    _retries=1,
                    _retry_delay=0,
                )

                attempts = []

                def execute(*args, **kwargs):
                    attempts.append(True)
                    kwargs["_stdout"].write(b"attempt-1" if len(attempts) == 1 else b"attempt-2")
                    channel = FakeChannel(1 if len(attempts) == 1 else 0)
                    return len(attempts) > 1, FakeBuffer("", channel)

                fake_run_command.side_effect = execute
                run_ops(state)

            with open(destination, "rb") as handle:
                assert handle.read() == b"prefixattempt-2"

        assert len(attempts) == 2

    @patch("time.sleep")
    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_retry_resends_a_generator_stdin(self, fake_run_command, fake_sleep):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(
            state,
            server.shell,
            "cat > /dest",
            _stdin=(line for line in ["header", "payload"]),
            _retries=1,
            _retry_delay=0,
        )

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(list(kwargs["_stdin"]))
            channel = FakeChannel(1 if len(attempts) == 1 else 0)
            return len(attempts) > 1, FakeBuffer("", channel)

        fake_run_command.side_effect = execute
        run_ops(state)

        # A generator is consumed by the first attempt: the retry must get the same lines,
        # not an exhausted iterator.
        assert attempts == [["header", "payload"], ["header", "payload"]]

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_generator_stdin_buffered_once_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        add_op(
            state,
            server.shell,
            "cat > /dest",
            _stdin=(line for line in ["header", "payload"]),
        )

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(list(kwargs["_stdin"]))
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        run_ops(state)

        # Both hosts must receive the same lines from the shared generator.
        assert attempts == [["header", "payload"], ["header", "payload"]]

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_seekable_binary_stream_stdin_is_reused_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        payload = b"x" * (64 * 1024 + 17)
        stdin = BytesIO(b"header" + payload)
        stdin.seek(len(b"header"))

        add_op(state, server.shell, "cat > /dest", _stdin=stdin)

        attempts = []

        def execute(*args, **kwargs):
            chunks = []
            while True:
                chunk = kwargs["_stdin"].read(4096)
                if not chunk:
                    break
                chunks.append(chunk)
            attempts.append(b"".join(chunks))
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        run_ops(state)

        assert sorted(attempts) == [payload, payload]

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_seekable_text_stream_stdin_is_reused_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        stdin = StringIO("header\npayload")
        add_op(state, server.shell, "cat > /dest", _stdin=stdin)

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(kwargs["_stdin"].read())
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        run_ops(state)

        assert attempts == ["header\npayload", "header\npayload"]

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_non_seekable_stdin_refused_for_multiple_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        class NonSeekableStream(RawIOBase):
            def readable(self):
                return True

            def seekable(self):
                return False

            def read(self, size=-1):
                return b"payload"

        with self.assertRaises(PyinfraError) as context:
            add_op(state, server.shell, "cat > /dest", _stdin=NonSeekableStream())

        assert "non-seekable" in str(context.exception)
        fake_run_command.assert_not_called()

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_string_command_generator_stdin_is_reused_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        shared_stdin = (line for line in ["header", "payload"])

        @operation()
        def write_stdin():
            yield StringCommand("cat > /dest", _stdin=shared_stdin)

        add_op(state, write_stdin)

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(list(kwargs["_stdin"]))
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        run_ops(state)

        assert sorted(attempts) == [["header", "payload"], ["header", "payload"]]

    def test_sudo_retry_resends_a_generator_stdin(self):
        inventory = make_inventory(hosts=("@local",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Pretend the askpass script already exists, so the retry does not run an extra
        # local process to create it.
        host = inventory.get_host("@local")
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass"

        add_op(
            state,
            server.shell,
            "cat > /dest",
            _stdin=(line for line in ["header", "payload"]),
            _sudo=True,
        )

        attempts = []

        def execute(*args, **kwargs):
            if "env LC_ALL=C sudo -n true" in args[0]:
                return 0, CommandOutput([OutputLine("stderr", "sudo: a password is required")])
            attempts.append(list(kwargs["stdin"]))
            if len(attempts) == 1:
                return 1, CommandOutput([OutputLine("stderr", "sudo: a password is required")])
            return 0, CommandOutput([])

        with (
            patch("pyinfra.connectors.local.run_local_process", side_effect=execute),
            patch("pyinfra.connectors.util.getpass", return_value="PASSWORD"),
        ):
            run_ops(state)

        assert attempts == [["header", "payload"], ["header", "payload"]]

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_retry_refuses_a_non_seekable_stdin_before_running(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        class NonSeekableStream(RawIOBase):
            """
            A stream that says it cannot be rewound. A real `IO[bytes]`, as the payload
            check requires, but no pipe under it: what the check reads is the same on every
            platform.
            """

            def seekable(self):
                return False

        add_op(state, server.shell, "cat > /dest", _stdin=NonSeekableStream(), _retries=1)

        # Refused up front, rather than after a first attempt has consumed the stream
        # and truncated the destination.
        with self.assertRaises(PyinfraError) as context:
            run_ops(state)

        assert "non-seekable" in str(context.exception)
        fake_run_command.assert_not_called()

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    def test_retry_max_attempts_failure(self, fake_run_command):
        """
        Test that operations stop retrying after max attempts and report failure.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Add operation with retry settings
        add_op(
            state,
            server.shell,
            'echo "testing max retries"',
            _retries=2,
            _retry_delay=0.1,
        )

        # Make all attempts fail
        fake_channel = FakeChannel(1)
        fake_run_command.return_value = (False, FakeBuffer("", fake_channel))

        # This should fail after all retries
        with self.assertRaises(PyinfraError) as e:
            run_ops(state)

        self.assertEqual(e.exception.args[0], "No hosts remaining!")

        # Check that run_shell_command was called the right number of times (1 original + 2 retries)
        self.assertEqual(fake_run_command.call_count, 3)

        somehost = inventory.get_host("somehost")

        # Operation should be marked as error
        self.assertEqual(state.results[somehost].success_ops, 0)
        self.assertEqual(state.results[somehost].error_ops, 1)

        # Get the operation hash
        op_hash = state.get_op_order()[0]

        # Check retry info
        op_meta = state.ops[somehost][op_hash].operation_meta
        self.assertEqual(op_meta.retry_attempts, 2)
        self.assertEqual(op_meta.max_retries, 2)
        self.assertTrue(op_meta.was_retried)
        self.assertFalse(op_meta.retry_succeeded)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    @patch("time.sleep")
    def test_retry_until_condition(self, fake_sleep, fake_run_command):
        """
        Test that operations retry based on the retry_until callable condition.
        """
        # Setup inventory and state using the utility function
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Create a counter to track retry_until calls
        call_counter = [0]

        # Create a retry_until function that returns True (retry) for first two calls
        def retry_until_func(output_data):
            call_counter[0] += 1
            return call_counter[0] < 3  # Retry twice, then stop

        # Add operation with retry_until
        add_op(
            state,
            server.shell,
            'echo "test retry_until"',
            _retries=3,
            _retry_delay=0.1,
            _retry_until=retry_until_func,
        )

        # Set up fake command execution - always succeed but with proper output format
        # Use the existing FakeBuffer/FakeChannel from test utils

        # First two calls trigger retry_until, third doesn't
        def command_side_effect(*args, **kwargs):
            # Create proper CommandOutput for the retry_until function to process
            lines = [OutputLine("stdout", "test output"), OutputLine("stderr", "no errors")]
            return True, CommandOutput(lines)

        fake_run_command.side_effect = command_side_effect

        # Run the operations
        run_ops(state)

        # The command should be called 3 times total (initial + 2 retries)
        self.assertEqual(fake_run_command.call_count, 3)

        # The retry_until function should be called 3 times
        self.assertEqual(call_counter[0], 3)

        # Get the operation metadata to check retry info
        somehost = inventory.get_host("somehost")
        op_hash = state.get_op_order()[0]
        op_meta = state.ops[somehost][op_hash].operation_meta

        # Check retry metadata
        self.assertEqual(op_meta.retry_attempts, 2)
        self.assertEqual(op_meta.max_retries, 3)
        self.assertTrue(op_meta.was_retried)
        self.assertTrue(op_meta.retry_succeeded)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    @patch("time.sleep")
    def test_retry_delay(self, fake_sleep, fake_run_command):
        """
        Test that retry delay is properly applied between attempts.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        retry_delay = 5

        # Add operation with retry settings
        add_op(
            state,
            server.shell,
            'echo "testing retry delay"',
            _retries=2,
            _retry_delay=retry_delay,
        )

        # Make first call fail, second succeed
        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                fake_channel = FakeChannel(1)
                return (False, FakeBuffer("", fake_channel))
            else:
                fake_channel = FakeChannel(0)
                return (True, FakeBuffer("", fake_channel))

        fake_run_command.side_effect = side_effect

        # Run the operation
        run_ops(state)

        # Check that sleep was called with the correct delay
        fake_sleep.assert_called_once_with(retry_delay)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    @patch("time.sleep")
    def test_retry_until_with_error_handling(self, fake_sleep, fake_run_command):
        """
        Test that operations handle errors in retry_until functions gracefully.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Create a retry_until function that raises an exception
        def failing_retry_until_func(output_data):
            raise ValueError("Test error in retry_until function")

        # Add operation with failing retry_until
        add_op(
            state,
            server.shell,
            'echo "test failing retry_until"',
            _retries=2,
            _retry_delay=0.1,
            _retry_until=failing_retry_until_func,
        )

        # Set up fake command execution

        def command_side_effect(*args, **kwargs):
            lines = [OutputLine("stdout", "test output"), OutputLine("stderr", "no errors")]
            return True, CommandOutput(lines)

        fake_run_command.side_effect = command_side_effect

        # Run the operations - should succeed despite retry_until error
        run_ops(state)

        # The command should be called only once (no retries due to error)
        self.assertEqual(fake_run_command.call_count, 1)

        # Verify operation completed successfully
        somehost = inventory.get_host("somehost")
        self.assertEqual(state.results[somehost].success_ops, 1)
        self.assertEqual(state.results[somehost].error_ops, 0)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    @patch("time.sleep")
    def test_retry_until_with_complex_output_parsing(self, fake_sleep, fake_run_command):
        """
        Test retry_until with complex output parsing scenarios.
        """
        inventory = make_inventory(hosts=("somehost",))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        # Track what output we've seen
        outputs_seen = []

        def complex_retry_until_func(output_data):
            # Store the output data for verification
            outputs_seen.append(output_data)

            # Check for specific patterns in stdout
            stdout_text = " ".join(output_data["stdout_lines"])

            # Continue retrying until we see "READY" in stdout
            return "READY" not in stdout_text

        # Add operation with complex retry_until
        add_op(
            state,
            server.shell,
            'echo "service status check"',
            _retries=3,
            _retry_delay=0.1,
            _retry_until=complex_retry_until_func,
        )

        # Set up fake command execution with changing output

        call_count = 0

        def command_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1

            if call_count == 1:
                lines = [
                    OutputLine("stdout", "Service starting..."),
                    OutputLine("stderr", "Loading config"),
                ]
            elif call_count == 2:
                lines = [
                    OutputLine("stdout", "Service initializing..."),
                    OutputLine("stderr", "Connecting to database"),
                ]
            else:  # call_count == 3
                lines = [
                    OutputLine("stdout", "Service READY"),
                    OutputLine("stderr", "All systems operational"),
                ]

            return True, CommandOutput(lines)

        fake_run_command.side_effect = command_side_effect

        # Run the operations
        run_ops(state)

        # The command should be called 3 times
        self.assertEqual(fake_run_command.call_count, 3)

        # Verify retry_until was called 3 times with correct data
        self.assertEqual(len(outputs_seen), 3)

        # Check the output data structure
        for output_data in outputs_seen:
            self.assertIn("stdout_lines", output_data)
            self.assertIn("stderr_lines", output_data)
            self.assertIn("commands", output_data)
            self.assertIn("executed_commands", output_data)
            self.assertIn("host", output_data)
            self.assertIn("operation", output_data)

        # Verify operation metadata
        somehost = inventory.get_host("somehost")
        op_hash = state.get_op_order()[0]
        op_meta = state.ops[somehost][op_hash].operation_meta

        self.assertEqual(op_meta.retry_attempts, 2)
        self.assertEqual(op_meta.max_retries, 3)
        self.assertTrue(op_meta.was_retried)
        self.assertTrue(op_meta.retry_succeeded)


class TestRunNoWaitOps(PatchSSHTestCase):
    """
    `no_wait` runs all of a host's operations in a single greenlet, so a failure leaves that
    greenlet as an exception rather than as a return value: it has to be read back, or the host
    is never failed and the run reports success.
    """

    def _make_state(self, hosts=("somehost",)):
        inventory = make_inventory(hosts=hosts)
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)
        return state, inventory

    def test_no_wait_fails_the_host_and_stops_its_operations(self):
        state, inventory = self._make_state()
        somehost = inventory.get_host("somehost")

        add_op(state, server.shell, commands=["/bin/false"])
        add_op(state, server.shell, commands=["echo second"])

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
            fake_run_command.return_value = (False, FakeBuffer("", FakeChannel(1)))

            with self.assertRaises(PyinfraError) as e:
                run_ops(state, no_wait=True)

        # The only host failed, so there is nothing left to run
        assert e.exception.args[0] == "No hosts remaining!"
        assert somehost in state.failed_hosts
        # The failing operation is counted, the one behind it never ran
        assert state.results[somehost].error_ops == 1
        assert state.results[somehost].success_ops == 0

    def test_no_wait_fails_only_the_failing_host(self):
        state, inventory = self._make_state(hosts=("somehost", "anotherhost"))
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        add_op(state, server.shell, commands=["echo hello"])

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
            fake_run_command.side_effect = [
                (False, FakeBuffer("", FakeChannel(1))),
                (True, FakeBuffer("output", FakeChannel(0))),
            ]

            # One host failing is not a reason to stop the run for the other one
            run_ops(state, no_wait=True)

        assert len(state.failed_hosts) == 1
        assert (somehost in state.failed_hosts) != (anotherhost in state.failed_hosts)

    def test_no_wait_reports_a_connector_error_as_a_host_failure(self):
        state, inventory = self._make_state()
        somehost = inventory.get_host("somehost")

        add_op(state, server.shell, commands=["echo hello"])

        def refuse(*args, **kwargs):
            raise PyinfraError("the connector refused")

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command", refuse):
            with self.assertRaises(PyinfraError) as e:
                run_ops(state, no_wait=True)

        assert e.exception.args[0] == "No hosts remaining!"
        assert somehost in state.failed_hosts

    def test_no_wait_only_runs_host_owned_ops(self):
        state, inventory = self._make_state(hosts=("somehost", "anotherhost"))
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        add_op(state, server.shell, commands=["echo one"], host=somehost)
        add_op(state, server.shell, commands=["echo two"], host=anotherhost)
        add_op(state, server.shell, commands=["echo three"])

        progress_calls = []

        class fake_spinner:
            def __init__(self, items, **kwargs):
                self.items = list(items)
                progress_calls.append(self.items)

            def __enter__(self):
                return lambda item: None

            def __exit__(self, *args):
                return False

        executed = []

        def record(self, command, print_output=False, print_input=False, **arguments):
            executed.append((self.host.name, str(command)))
            return True, FakeBuffer("output", FakeChannel(0))

        with patch(
            "pyinfra.connectors.ssh.SSHConnector.run_shell_command",
            side_effect=record,
            autospec=True,
        ):
            with patch("pyinfra.api.operations.progress_spinner", fake_spinner):
                with self.assertLogs("pyinfra", level="INFO") as logs:
                    run_ops(state, no_wait=True)

        assert not any("Skipped" in line for line in logs.output)
        assert len(executed) == 4
        assert {name for name, _ in executed} == {"somehost", "anotherhost"}
        assert sum(1 for name, _ in executed if name == "somehost") == 2
        assert sum(1 for name, _ in executed if name == "anotherhost") == 2
        assert state.results[somehost].success_ops == 2
        assert state.results[anotherhost].success_ops == 2
        assert len(progress_calls) == 1
        assert len(progress_calls[0]) == 4

    def test_nested_op_no_wait_does_not_rerun(self):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)

        pyinfra.is_cli = True

        def callback():
            server.shell(commands="echo inner")

        try:
            with ctx_state.use(state):
                for host in inventory:
                    with ctx_host.use(host):
                        python.call(function=callback)

                run_ops(state, no_wait=True)
        finally:
            pyinfra.is_cli = False

        for host in inventory:
            assert state.results[host].success_ops == 2
            assert state.results[host].error_ops == 0

        disconnect_all(state)


class TestRunSerialOps(PatchSSHTestCase):
    def _make_state(self, hosts=("somehost",)):
        inventory = make_inventory(hosts=hosts)
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        connect_all(state)
        return state, inventory

    def test_serial_only_runs_host_owned_ops(self):
        state, inventory = self._make_state(hosts=("somehost", "anotherhost"))
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        add_op(state, server.shell, commands=["echo one"], host=somehost)
        add_op(state, server.shell, commands=["echo two"], host=anotherhost)
        add_op(state, server.shell, commands=["echo three"])

        progress_calls = []

        class fake_spinner:
            def __init__(self, items, **kwargs):
                self.items = list(items)
                progress_calls.append(self.items)

            def __enter__(self):
                return lambda item: None

            def __exit__(self, *args):
                return False

        executed = []

        def record(self, command, print_output=False, print_input=False, **arguments):
            executed.append((self.host.name, str(command)))
            return True, FakeBuffer("output", FakeChannel(0))

        with patch(
            "pyinfra.connectors.ssh.SSHConnector.run_shell_command",
            side_effect=record,
            autospec=True,
        ):
            with patch("pyinfra.api.operations.progress_spinner", fake_spinner):
                with self.assertLogs("pyinfra", level="INFO") as logs:
                    run_ops(state, serial=True)

        assert not any("Skipped" in line for line in logs.output)
        assert len(executed) == 4
        assert [name for name, _ in executed].count("somehost") == 2
        assert [name for name, _ in executed].count("anotherhost") == 2
        # each host's ops run contiguously (serial per host); host order may vary
        executed_hosts = [name for name, _ in executed]
        assert executed_hosts in (
            ["somehost", "somehost", "anotherhost", "anotherhost"],
            ["anotherhost", "anotherhost", "somehost", "somehost"],
        )
        assert state.results[somehost].success_ops == 2
        assert state.results[anotherhost].success_ops == 2
        # one progress spinner per host, each with only that host's ops
        assert len(progress_calls) == 2
        assert len(progress_calls[0]) == 2
        assert len(progress_calls[1]) == 2

    def test_nested_op_serial_does_not_rerun(self):
        state, inventory = self._make_state(hosts=("somehost", "anotherhost"))
        pyinfra.is_cli = True

        def callback():
            server.shell(commands="echo inner")

        try:
            with ctx_state.use(state):
                for host in inventory:
                    with ctx_host.use(host):
                        python.call(function=callback)

                run_ops(state, serial=True)
        finally:
            pyinfra.is_cli = False

        for host in inventory:
            assert state.results[host].success_ops == 2
            assert state.results[host].error_ops == 0

        disconnect_all(state)


class TestRunSingleOpFailPercent(PatchSSHTestCase):
    """
    `_serial` and `_parallel` run an operation on one host or batch at a time, so a host that
    fails has to be failed before the next one starts, or the fail percent can't stop the run.
    """

    def _make_state(self, fail_percent=None):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config(FAIL_PERCENT=fail_percent))
        state.current_stage = StateStage.Prepare
        connect_all(state)
        return state

    def _run_failing_op(self, state, **op_kwargs):
        add_op(state, server.shell, "/bin/false", **op_kwargs)

        with patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command") as fake_run_command:
            fake_run_command.return_value = (False, FakeBuffer("", FakeChannel(127)))

            with self.assertRaises(PyinfraError) as e:
                run_ops(state)

        return e.exception, fake_run_command.call_count

    def test_serial_op_stops_at_fail_percent(self):
        state = self._make_state(fail_percent=0)
        exception, call_count = self._run_failing_op(state, _serial=True)

        assert exception.args[0] == "Over 0% of hosts failed (50%)"
        # The second host never ran the operation
        assert call_count == 1
        assert len(state.failed_hosts) == 1

    def test_parallel_op_stops_at_fail_percent(self):
        state = self._make_state(fail_percent=0)
        exception, call_count = self._run_failing_op(state, _parallel=1)

        assert exception.args[0] == "Over 0% of hosts failed (50%)"
        # The second batch never ran the operation
        assert call_count == 1
        assert len(state.failed_hosts) == 1

    def test_serial_op_without_fail_percent_runs_on_all_hosts(self):
        state = self._make_state()
        exception, call_count = self._run_failing_op(state, _serial=True)

        assert exception.args[0] == "No hosts remaining!"
        assert call_count == 2
        assert len(state.failed_hosts) == 2


this_filename = path.join("tests", "test_api", "test_api_operations.py")
