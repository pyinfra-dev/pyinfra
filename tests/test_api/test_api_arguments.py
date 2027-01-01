from io import BytesIO, StringIO
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from pyinfra.api import Config, Host, Inventory, State
from pyinfra.api.arguments import AllArguments, pop_global_arguments
from pyinfra.api.exceptions import ArgumentTypeError
from pyinfra.api.host import HostData


class TestOperationKwargs(TestCase):
    def test_get_from_config(self):
        config = Config(SUDO="config-value")
        inventory = Inventory((("somehost",), {}))

        state = State(config=config, inventory=inventory)
        host = inventory.get_host("somehost")

        kwargs, _ = pop_global_arguments(state, host, {})
        assert kwargs.get("_sudo") == "config-value"

    def test_get_from_host(self):
        config = Config(SUDO="config-value")
        inventory = Inventory(([("somehost", {"_sudo": True})], {}))

        state = State(config=config, inventory=inventory)
        host = inventory.get_host("somehost")

        kwargs, _ = pop_global_arguments(state, host, {})
        assert kwargs.get("_sudo") is True

    def test_get_from_state_deploy_kwargs(self):
        config = Config(SUDO="config-value")
        inventory = Inventory(([("somehost", {"_sudo": False})], {}))
        somehost = inventory.get_host("somehost")
        assert isinstance(somehost, Host)

        state = State(config=config, inventory=inventory)
        host = inventory.get_host("somehost")
        somehost.current_deploy_kwargs = cast(AllArguments, {"_sudo": True})

        kwargs, keys = pop_global_arguments(state, host, {})
        assert kwargs.get("_sudo") is True

    def test_get_from_kwargs(self):
        config = Config(SUDO="config-value")
        inventory = Inventory(([("somehost", {"_sudo": False})], {}))
        somehost = inventory.get_host("somehost")
        assert isinstance(somehost, Host)

        state = State(config=config, inventory=inventory)
        somehost.current_deploy_kwargs = cast(
            AllArguments,
            {
                "_sudo": False,
                "_sudo_user": "deploy-kwarg-user",
            },
        )

        kwargs, keys = pop_global_arguments(state, somehost, {"_sudo": True})
        assert kwargs.get("_sudo") is True
        assert kwargs.get("_sudo_user") == "deploy-kwarg-user"
        assert "_sudo" in keys

    def test_host_data_sources_are_used_in_order(self):
        inventory = Inventory(
            ([("somehost", {"_sudo_user": "host", "_su_user": "host"})], {"_chdir": "all"}),
            override_data={"_sudo_user": "override"},
            first=(["somehost"], {"_su_user": "first", "_doas_user": "first", "_chdir": "first"}),
            second=(["somehost"], {"_doas_user": "second"}),
        )
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")
        host.current_deploy_data = {"_chdir": "deploy", "_shell_executable": "deploy"}

        kwargs, keys = pop_global_arguments(state, host, {})
        assert kwargs.get("_sudo_user") == "override"
        assert kwargs.get("_su_user") == "host"
        assert kwargs.get("_doas_user") == "second"
        assert kwargs.get("_chdir") == "first"
        assert kwargs.get("_shell_executable") == "deploy"
        assert keys == []

    def test_host_data_set_during_the_deploy_is_used(self):
        inventory = Inventory(([("somehost", {"_sudo_user": "host"})], {}))
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")

        assert pop_global_arguments(state, host, {})[0].get("_sudo_user") == "host"
        host.data._sudo_user = "changed"
        assert pop_global_arguments(state, host, {})[0].get("_sudo_user") == "changed"

    def test_false_and_none_in_host_data_override_the_config(self):
        inventory = Inventory(([("somehost", {"_sudo": False, "_sudo_user": None})], {}))
        state = State(config=Config(SUDO=True, SUDO_USER="config"), inventory=inventory)
        host = inventory.get_host("somehost")

        kwargs, _ = pop_global_arguments(state, host, {})
        assert kwargs.get("_sudo") is False
        assert kwargs.get("_sudo_user") is None

    def test_host_data_values_are_copied(self):
        exit_codes = [0, 1]
        inventory = Inventory(([("somehost", {"_success_exit_codes": exit_codes})], {}))
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")

        kwargs, _ = pop_global_arguments(state, host, {})
        kwargs["_success_exit_codes"].append(2)
        assert exit_codes == [0, 1]

    def test_host_data_is_merged_once(self):
        inventory = Inventory(([("somehost", {"_sudo": True})], {}), group=(["somehost"], {}))
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")

        with (
            patch.object(HostData, "__getattr__", side_effect=AssertionError("single lookup")),
            patch.object(
                inventory, "get_groups_data", wraps=inventory.get_groups_data
            ) as get_groups_data,
        ):
            kwargs, _ = pop_global_arguments(state, host, {})

        assert kwargs.get("_sudo") is True
        assert get_groups_data.call_count == 1

    def test_stdout_accepts_a_binary_sink(self):
        inventory = Inventory((("somehost",), {}))
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")

        sink = BytesIO()
        kwargs, _ = pop_global_arguments(state, host, {"_stdout": sink})
        assert kwargs.get("_stdout") is sink

    def test_stdout_rejects_a_text_sink(self):
        inventory = Inventory((("somehost",), {}))
        state = State(config=Config(), inventory=inventory)
        host = inventory.get_host("somehost")

        with self.assertRaises(ArgumentTypeError) as context:
            pop_global_arguments(state, host, {"_stdout": StringIO()})

        assert "_stdout" in str(context.exception)
