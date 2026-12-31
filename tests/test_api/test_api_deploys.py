from unittest.mock import patch

from pyinfra.api import Config, State, StringCommand
from pyinfra.api.connect import connect_all, disconnect_all
from pyinfra.api.deploy import add_deploy, deploy
from pyinfra.api.operations import run_ops
from pyinfra.api.state import StateStage
from pyinfra.connectors.util import CommandOutput
from pyinfra.operations import server

from ..fake_ssh import AsyncPatchSSHTestCase
from ..util import make_inventory


class TestDeploysApi(AsyncPatchSSHTestCase):
    async def test_deploy(self):
        inventory = make_inventory()
        somehost = inventory.get_host("somehost")
        anotherhost = inventory.get_host("anotherhost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        # Enable printing on this test to catch any exceptions in the formatting
        state.print_output = True
        state.print_input = True
        state.print_fact_info = True
        state.print_noop_info = True

        await connect_all(state)

        @deploy()
        def test_deploy(state=None, host=None):
            server.shell(commands=["echo first command"])
            server.shell(commands=["echo second command"])

        await add_deploy(state, test_deploy)

        op_order = state.get_op_order()

        # Ensure we have an op
        assert len(op_order) == 2

        # Ensure run ops works
        await run_ops(state)

        first_op_hash = op_order[0]
        assert state.op_meta[first_op_hash].names == {"test_deploy | server.shell"}
        assert state.ops[somehost][first_op_hash].operation_meta._commands == [
            StringCommand("echo first command"),
        ]
        assert state.ops[anotherhost][first_op_hash].operation_meta._commands == [
            StringCommand("echo first command"),
        ]

        second_op_hash = op_order[1]
        assert state.op_meta[second_op_hash].names == {"test_deploy | server.shell"}
        assert state.ops[somehost][second_op_hash].operation_meta._commands == [
            StringCommand("echo second command"),
        ]
        assert state.ops[anotherhost][second_op_hash].operation_meta._commands == [
            StringCommand("echo second command"),
        ]

        # Ensure ops completed OK
        assert state.results[somehost].success_ops == 2
        assert state.results[somehost].ops == 2
        assert state.results[anotherhost].success_ops == 2
        assert state.results[anotherhost].ops == 2

        # And w/o errors
        assert state.results[somehost].error_ops == 0
        assert state.results[anotherhost].error_ops == 0

        await disconnect_all(state)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    async def test_deploy_generator_stdin_buffered_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        await connect_all(state)

        @deploy()
        def test_deploy():
            server.shell("cat > /dest")

        await add_deploy(state, test_deploy, _stdin=(line for line in ["header", "payload"]))

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(list(kwargs["_stdin"]))
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        await run_ops(state)

        assert sorted(attempts) == [["header", "payload"], ["header", "payload"]]
        await disconnect_all(state)

    @patch("pyinfra.connectors.ssh.SSHConnector.run_shell_command")
    async def test_deploy_closure_generator_stdin_buffered_for_all_hosts(self, fake_run_command):
        inventory = make_inventory(hosts=("somehost", "anotherhost"))
        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare
        await connect_all(state)

        shared_stdin = (line for line in ["header", "payload"])

        @deploy()
        def test_deploy():
            server.shell("cat > /dest", _stdin=shared_stdin)

        await add_deploy(state, test_deploy)

        attempts = []

        def execute(*args, **kwargs):
            attempts.append(list(kwargs["_stdin"]))
            return True, CommandOutput([])

        fake_run_command.side_effect = execute
        await run_ops(state)

        assert sorted(attempts) == [["header", "payload"], ["header", "payload"]]
        await disconnect_all(state)

    async def test_nested_deploy(self):
        inventory = make_inventory()
        somehost = inventory.get_host("somehost")

        state = State(inventory, Config())
        state.current_stage = StateStage.Prepare

        # Enable printing on this test to catch any exceptions in the formatting
        state.print_output = True
        state.print_input = True
        state.print_fact_info = True
        state.print_noop_info = True

        await connect_all(state)

        @deploy()
        def test_nested_deploy():
            server.shell(commands=["echo nested command"])

        @deploy()
        def test_deploy():
            server.shell(commands=["echo first command"])
            test_nested_deploy()
            server.shell(commands=["echo second command"])

        await add_deploy(state, test_deploy)

        op_order = state.get_op_order()

        # Ensure we have an op
        assert len(op_order) == 3

        # Ensure run ops works
        await run_ops(state)

        first_op_hash = op_order[0]
        assert state.op_meta[first_op_hash].names == {"test_deploy | server.shell"}
        assert state.ops[somehost][first_op_hash].operation_meta._commands == [
            StringCommand("echo first command"),
        ]

        second_op_hash = op_order[1]
        assert state.op_meta[second_op_hash].names == {
            "test_deploy | test_nested_deploy | server.shell",
        }
        assert state.ops[somehost][second_op_hash].operation_meta._commands == [
            StringCommand("echo nested command"),
        ]

        third_op_hash = op_order[2]
        assert state.op_meta[third_op_hash].names == {"test_deploy | server.shell"}
        assert state.ops[somehost][third_op_hash].operation_meta._commands == [
            StringCommand("echo second command"),
        ]

    def test_nested_host_conditions_are_combined(self):
        inventory = make_inventory()
        State(inventory, Config())
        host = inventory.get_host("somehost")

        def outer():
            return True

        def inner():
            return True

        with host.when(outer):
            with host.arguments(_sudo=True):
                assert host.current_deploy_kwargs == {"_sudo": True, "_if": [outer]}

        with host.arguments(_if=outer):
            with host.when(inner):
                assert host.current_deploy_kwargs["_if"] == [outer, inner]

    def test_blocks_inherit_enclosing_arguments_and_data(self):
        inventory = make_inventory()
        State(inventory, Config())
        host = inventory.get_host("somehost")

        def condition():
            return True

        with host.deploy("outer", {"_sudo": True, "_chdir": "/a"}, {"key": "value"}):
            with host.when(condition):
                assert host.current_deploy_kwargs == {
                    "_sudo": True,
                    "_chdir": "/a",
                    "_if": [condition],
                }
                assert host.data.key == "value"

            with host.arguments(_chdir="/b"):
                assert host.current_deploy_kwargs == {"_sudo": True, "_chdir": "/b"}
                assert host.data.key == "value"

            assert host.current_deploy_kwargs == {"_sudo": True, "_chdir": "/a"}
