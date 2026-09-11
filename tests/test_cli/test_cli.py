import asyncio
import json
import os
from os import path
from unittest import TestCase
from unittest.mock import PropertyMock, patch

from pyinfra.api import Host, Inventory
from pyinfra_cli.cli import (
    _apply_inventory_exclude,
    _apply_inventory_limit,
    _main,
    _set_override_data,
)
from pyinfra_cli.exceptions import CliError
from pyinfra_cli.progress import DeployProgress

from ..fake_ssh import PatchSSHTestCase
from .util import run_cli


def run_main(**kwargs):
    return asyncio.run(_main(**kwargs))


class TestCliEagerFlags(TestCase):
    def test_print_help(self):
        result = run_cli("--version")
        assert result.exit_code == 0, result.stderr

        result = run_cli("--help")
        assert result.exit_code == 0, result.stderr

    def test_support_standalone(self):
        # `pyinfra --support` must work without INVENTORY/OPERATIONS: the crash
        # handler tells users to run exactly this.
        result = run_cli("--support")
        assert result.exit_code == 0, result.stderr
        assert "pyinfra: v" in result.stderr


class TestCliYesEnvVar(TestCase):
    def _parse_yes(self, value):
        import os

        from pyinfra_cli.cli import app

        os.environ["PYINFRA_YES"] = value
        try:
            _, bound, _ = app.parse_args(["inv.py", "server.shell", "x"], exit_on_error=False)
            return bound.arguments["yes"]
        finally:
            del os.environ["PYINFRA_YES"]

    def test_empty_is_false(self):
        assert self._parse_yes("") is False

    def test_whitespace_is_false(self):
        assert self._parse_yes("  ") is False

    def test_on_off(self):
        assert self._parse_yes("on") is True
        assert self._parse_yes("off") is False

    def test_numeric(self):
        assert self._parse_yes("1") is True
        assert self._parse_yes("0") is False

    def test_true_false_any_case(self):
        assert self._parse_yes("true") is True
        assert self._parse_yes("False") is False

    def test_invalid_value_errors(self):
        import os

        from cyclopts import CycloptsError

        from pyinfra_cli.cli import app

        os.environ["PYINFRA_YES"] = "junk"
        try:
            with self.assertRaises(CycloptsError):
                app.parse_args(["inv.py", "x"], exit_on_error=False, print_error=False)
        finally:
            del os.environ["PYINFRA_YES"]


class TestOperationCli(PatchSSHTestCase):
    def test_tty_progress_selection_uses_user_setting_before_spinner_default(self):
        for setting in (None, "off", "on"):
            with self.subTest(setting=setting), patch.dict(os.environ):
                if setting is None:
                    os.environ.pop("PYINFRA_PROGRESS", None)
                else:
                    os.environ["PYINFRA_PROGRESS"] = setting
                with (
                    patch(
                        "rich.console.Console.is_terminal",
                        new_callable=PropertyMock,
                        return_value=True,
                    ),
                    patch("pyinfra_cli.progress._stderr_is_tty", return_value=True),
                    patch("pyinfra_cli.cli.DeployProgress", wraps=DeployProgress) as make_tree,
                ):
                    # Repeat the full CLI path: its temporary spinner default
                    # must not turn the next invocation into an implicit opt-out.
                    for _ in range(2):
                        make_tree.reset_mock()
                        result = run_cli(
                            "-y",
                            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
                            "server.shell",
                            "echo hi",
                        )
                        assert result.exit_code == 0, result.stderr
                        assert make_tree.call_count == (0 if setting == "off" else 1)
                        assert os.environ.get("PYINFRA_PROGRESS") == setting

    def test_unset_progress_is_restored_after_cli_failure(self):
        with patch.dict(os.environ):
            os.environ.pop("PYINFRA_PROGRESS", None)
            result = run_cli(
                "-y",
                path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
                "not_a_module.shell",
            )
            assert result.exit_code == 1
            assert "PYINFRA_PROGRESS" not in os.environ

    def test_invalid_operation_module(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "not_a_module.shell",
        )
        assert result.exit_code == 1, result.stderr
        assert "No such module: not_a_module"

    def test_invalid_operation_function(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "server.not_an_operation",
        )
        assert result.exit_code == 1, result.stderr
        assert "No such operation: server.not_an_operation"

    def test_deploy_operation(self):
        result = run_cli(
            "-y",
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "server.shell",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_deploy_operation_with_all(self):
        result = run_cli(
            "-y",
            path.join("tests", "test_cli", "deploy", "inventories", "inventory_all.py"),
            "server.shell",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_deploy_operation_json_args(self):
        result = run_cli(
            "-y",
            path.join("tests", "test_cli", "deploy", "inventories", "inventory_all.py"),
            "server.shell",
            '[["echo hi"], {}]',
        )
        assert result.exit_code == 0, result.stderr


class TestFactCli(PatchSSHTestCase):
    def test_get_fact(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "fact",
            "server.Os",
        )
        assert result.exit_code == 0, result.stderr
        assert '"somehost": null' in result.stderr

    def test_get_fact_with_kwargs(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "fact",
            "files.File",
            "path=.",
        )
        assert result.exit_code == 0, result.stderr
        assert '"somehost": null' in result.stderr


class TestExecCli(PatchSSHTestCase):
    def test_exec_command(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_exec_command_with_options(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--sudo",
            "--sudo-user",
            "pyinfra",
            "--su-user",
            "pyinfrawhat",
            "--port",
            "1022",
            "--user",
            "ubuntu",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_exec_command_with_serial(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--serial",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_exec_command_with_no_wait(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--no-wait",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_exec_command_with_debug_operations(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--debug-operations",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr

    def test_exec_command_with_debug_facts(self):
        result = run_cli(
            path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
            "exec",
            "--debug-facts",
            "--",
            "echo hi",
        )
        assert result.exit_code == 0, result.stderr


class TestJsonOutput(PatchSSHTestCase):
    inventory = path.join("tests", "test_cli", "deploy", "inventories", "inventory.py")

    def _parse_stdout(self, result):
        assert result.exit_code == 0, result.stderr
        assert result.stdout, "stdout must not be empty in --json mode"
        return json.loads(result.stdout)

    def test_json_debug_inventory(self):
        result = run_cli("--json", self.inventory, "debug-inventory")
        payload = self._parse_stdout(result)
        assert isinstance(payload, list)
        names = {host["name"] for host in payload}
        assert {"somehost", "anotherhost"} <= names
        for host in payload:
            assert set(host.keys()) == {"name", "groups", "data"}

    def test_json_debug_inventory_unserializable_data(self):
        # One value that isn't JSON serialisable shouldn't fail the whole output (#2025)
        group_data = path.join("tests", "test_cli", "group_data_objects")
        result = run_cli(
            "--json", "somehost,anotherhost", f"--group-data={group_data}", "debug-inventory"
        )
        data = self._parse_stdout(result)[0]["data"]
        assert data["Complex"] == "Class: Complex"
        assert data["extra"] == {"id": 42, "addr": "192.168.0.42"}
        assert data["opaque"] == "<Opaque>"
        assert data["simple"] == "still shown"

    def test_json_fact(self):
        result = run_cli("--json", self.inventory, "fact", "server.Os")
        payload = self._parse_stdout(result)
        assert "server.Os" in payload
        assert "somehost" in payload["server.Os"]

    def test_json_dry_run(self):
        result = run_cli("--json", "--dry", self.inventory, "exec", "--", "echo hi")
        payload = self._parse_stdout(result)
        assert "plan" in payload
        assert payload["results"] is None
        assert isinstance(payload["plan"], list)
        assert payload["plan"]
        first_op = payload["plan"][0]
        assert first_op["names"] == ["server.shell"]
        assert "op_hash" in first_op

    def test_json_deploy_results(self):
        result = run_cli("-y", "--json", self.inventory, "exec", "--", "echo hi")
        payload = self._parse_stdout(result)
        assert "plan" in payload
        assert payload["results"] is not None
        results = payload["results"]
        assert set(results.keys()) == {"operations", "totals", "failed_hosts"}
        assert results["totals"]["hosts"] >= 1
        assert results["failed_hosts"] == []

    def test_json_debug_operations(self):
        result = run_cli(
            "--json",
            "--debug-operations",
            self.inventory,
            "exec",
            "--",
            "echo hi",
        )
        payload = self._parse_stdout(result)
        assert set(payload.keys()) == {"operations", "op_meta", "op_order"}
        assert isinstance(payload["op_order"], list)
        assert payload["op_order"]

    def test_json_deploy_without_yes_does_not_apply(self):
        # Regression for pyinfra-dev/pyinfra#1662 review: --json must not
        # imply --yes. A diffable operation run with --json and no --yes
        # prints the proposed changes and exits without mutating the host.
        result = run_cli("--json", self.inventory, "server.shell", "echo hi")
        payload = self._parse_stdout(result)
        assert payload["results"] is None
        assert isinstance(payload["plan"], list)
        assert payload["plan"]

    def test_json_deploy_with_yes_applies(self):
        result = run_cli("-y", "--json", self.inventory, "server.shell", "echo hi")
        payload = self._parse_stdout(result)
        assert payload["results"] is not None
        assert set(payload["results"].keys()) == {"operations", "totals", "failed_hosts"}

    def test_json_deploy_with_exclude(self):
        result = run_cli(
            "-y",
            "--json",
            "--exclude",
            "somehost",
            self.inventory,
            "exec",
            "--",
            "echo hi",
        )
        payload = self._parse_stdout(result)
        operation = payload["results"]["operations"][0]
        assert operation["hosts"] == 1
        assert operation["success"] == ["anotherhost"]


class TestCliOverrideData(TestCase):
    def test_data_argument_without_equals_errors(self):
        with self.assertRaises(CliError) as context:
            _set_override_data(("no_equals_sign",), None, None, None, None, None)

        assert context.exception.message == (
            "Invalid data argument: `no_equals_sign`, should be in the format `key=value`"
        )

    def test_data_argument_key_value(self):
        assert _set_override_data(("foo=bar",), None, None, None, None, None) == {"foo": "bar"}

    def test_data_argument_value_with_equals(self):
        assert _set_override_data(("foo=bar=baz",), None, None, None, None, None) == {
            "foo": "bar=baz"
        }


class TestCliLimitExclude(TestCase):
    def setUp(self):
        self.inventory = Inventory(
            (
                [
                    "app-1.net",
                    "app-2.net",
                    "db-1.net",
                    "db-2.net",
                ],
                {},
            ),
            app_servers=(["app-1.net", "app-2.net"], {}),
            db_servers=(["db-1.net", "db-2.net"], {}),
        )

    def _host_names(self, hosts: list[Host] | None) -> set[str]:
        assert hosts is not None
        return {host.name for host in hosts}

    def test_apply_inventory_exclude_host(self):
        initial_limit = _apply_inventory_limit(self.inventory, None)
        limited_hosts = _apply_inventory_exclude(
            self.inventory,
            initial_limit,
            ("app-2.net",),
        )

        assert self._host_names(limited_hosts) == {
            "app-1.net",
            "db-1.net",
            "db-2.net",
        }

    def test_apply_inventory_exclude_glob(self):
        initial_limit = _apply_inventory_limit(self.inventory, None)
        limited_hosts = _apply_inventory_exclude(self.inventory, initial_limit, ("db*",))

        assert self._host_names(limited_hosts) == {"app-1.net", "app-2.net"}

    def test_apply_inventory_exclude_group(self):
        initial_limit = _apply_inventory_limit(self.inventory, None)
        limited_hosts = _apply_inventory_exclude(
            self.inventory,
            initial_limit,
            ("db_servers",),
        )

        assert self._host_names(limited_hosts) == {"app-1.net", "app-2.net"}

    def test_apply_inventory_limit_then_exclude(self):
        initial_limit = _apply_inventory_limit(self.inventory, ("app_servers",))
        limited_hosts = _apply_inventory_exclude(
            self.inventory,
            initial_limit,
            ("app-2.net",),
        )

        assert self._host_names(limited_hosts) == {"app-1.net"}

    def test_apply_inventory_exclude_no_match_warns(self):
        initial_limit = _apply_inventory_limit(self.inventory, None)

        with self.assertLogs("pyinfra", level="WARNING") as logs:
            limited_hosts = _apply_inventory_exclude(
                self.inventory,
                initial_limit,
                ("missing-host",),
            )

        assert self._host_names(limited_hosts) == {
            "app-1.net",
            "app-2.net",
            "db-1.net",
            "db-2.net",
        }
        assert "No host matches found for --exclude pattern: missing-host" in "\n".join(logs.output)

    def test_apply_inventory_exclude_all_hosts(self):
        initial_limit = _apply_inventory_limit(self.inventory, None)
        limited_hosts = _apply_inventory_exclude(self.inventory, initial_limit, ("*",))

        assert limited_hosts == []


class TestDirectMainExecution(PatchSSHTestCase):
    """
    These tests are very similar as above, without the click wrappers - basically
    here because coverage.py fails to properly detect all the code under the wrapper.
    """

    def test_deploy_operation_direct(self):
        with self.assertRaises(SystemExit) as e:
            run_main(
                inventory=path.join("tests", "test_cli", "deploy", "inventories", "inventory.py"),
                operations=["server.shell", "echo hi"],
                chdir=None,
                group_data=None,
                verbosity=0,
                ssh_user=None,
                ssh_port=None,
                ssh_key=None,
                ssh_key_password=None,
                ssh_password=None,
                ssh_password_prompt=False,
                same_sudo_password=False,
                sudo=False,
                sudo_user=None,
                use_sudo_password=False,
                use_sudo_login=False,
                su_user=None,
                dzdo=False,
                dzdo_user=None,
                parallel=None,
                fail_percent=0,
                dry=False,
                yes=True,
                limit=None,
                exclude=tuple(),
                no_wait=False,
                serial=False,
                shell_executable=None,
                data=tuple(),
                debug=False,
                debug_facts=False,
                debug_all=False,
                debug_operations=False,
                config_filename="config.py",
                diff=True,
                retry=0,
                retry_delay=5,
            )
            assert e.args == (0,)
