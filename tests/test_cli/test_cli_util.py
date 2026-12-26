import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from io import StringIO
from unittest import TestCase

import pytest

from pyinfra.operations import server
from pyinfra_cli.commands import get_func_and_args
from pyinfra_cli.exceptions import CliError
from pyinfra_cli.util import json_encode, parse_cli_arg, try_import_module_attribute


class TestCliUtil(TestCase):
    def test_json_encode_function(self):
        assert json_encode(get_func_and_args) == "Function: get_func_and_args"

    def test_json_encode_datetime(self):
        now = datetime.now(timezone.utc)
        assert json_encode(now) == now.isoformat()

    def test_json_encode_file(self):
        file = StringIO()
        assert json_encode(file) == "In memory file: "

    def test_json_encode_set(self):
        assert json_encode({1, 2, 3}) == [1, 2, 3]

    def test_json_encode_enum(self):
        class Color(Enum):
            RED = "red"

        assert json_encode(Color.RED) == "red"

    def test_json_encode_dataclass(self):
        @dataclass
        class Point:
            x: int
            y: int

        assert json_encode(Point(1, 2)) == {"x": 1, "y": 2}

    def test_json_encode_dataclass_prefers_to_json(self):
        @dataclass
        class WithCustomJson:
            value: int

            def to_json(self):
                return {"custom": self.value}

        assert json_encode(WithCustomJson(1)) == {"custom": 1}

    def test_json_encode_class(self):
        class Plain:
            pass

        assert json_encode(Plain) == "Class: Plain"

    def test_json_encode_class_prefers_to_json(self):
        class WithClassJson:
            @classmethod
            def to_json(cls):
                return {"custom": cls.__name__}

        assert json_encode(WithClassJson) == {"custom": "WithClassJson"}

    def test_json_encode_class_with_instance_to_json(self):
        # to_json needs an instance here, so it can't be called on the class
        class WithInstanceJson:
            def to_json(self):
                return {"custom": 1}

        assert json_encode(WithInstanceJson) == "Class: WithInstanceJson"
        assert json_encode(WithInstanceJson()) == {"custom": 1}

    def test_json_encode_unknown_object_uses_repr(self):
        class Opaque:
            def __repr__(self):
                return "<Opaque>"

        assert json_encode(Opaque()) == "<Opaque>"

    def test_setup_no_module(self):
        with self.assertRaises(CliError) as context:
            get_func_and_args(("no.op",))
        assert context.exception.message == "No such module: no"

    def test_setup_no_op(self):
        with self.assertRaises(CliError) as context:
            get_func_and_args(("server.no",))

        assert context.exception.message == "No such attribute in module server: no"

    def test_setup_op_and_args(self):
        commands = ("pyinfra.operations.server.user", "one", "two", "hello=world")

        assert get_func_and_args(commands) == (
            server.user,
            (["one", "two"], {"hello": "world"}),
        )

    def test_setup_op_and_json_args(self):
        commands = ("server.user", '[["one", "two"], {"hello": "world"}]')

        assert get_func_and_args(commands) == (
            server.user,
            (["one", "two"], {"hello": "world"}),
        )

    def test_setup_op_and_python_literal_list_kwarg(self):
        commands = ("server.user", "one", "groups=['wheel', 'docker']")

        assert get_func_and_args(commands) == (
            server.user,
            (["one"], {"groups": ["wheel", "docker"]}),
        )

    def test_parse_cli_arg_preserves_unwrapped_comma_values(self):
        assert parse_cli_arg("80,443") == "80,443"


@pytest.fixture(scope="function")
def user_sys_path():
    user_pkg = os.path.dirname(__file__) + "/user"
    sys.path.append(user_pkg)
    yield None
    sys.path.pop()
    to_rm = []
    for k, v in sys.modules.items():
        v = getattr(v, "__file__", "")
        if isinstance(v, str) and v.startswith(user_pkg):
            to_rm.append(k)
    for k in to_rm:
        del sys.modules[k]


# def test_no_user_op():
#     commands = ('test_ops.dummy_op', 'arg1', 'arg2')
#     with pytest.raises(CliError, match='^No such module: test_ops$'):
#         get_func_and_args(commands)


def test_user_op(user_sys_path):
    commands = ("test_ops.dummy_op", "arg1", "arg2")
    res = get_func_and_args(commands)

    import test_ops

    assert res == (test_ops.dummy_op, (["arg1", "arg2"], {}))


def test_try_import_module_attribute_falls_through_when_attr_missing(monkeypatch, tmp_path):
    # Regression for pyinfra-dev/pyinfra#1747: when a top-level module that
    # collides with a pyinfra fact/operation is importable but lacks the
    # requested attribute, the bare candidate must not short-circuit the
    # prefixed candidate.
    stub_pip = tmp_path / "pip"
    stub_pip.mkdir()
    (stub_pip / "__init__.py").write_text("")

    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "pip", raising=False)

    from pyinfra.facts.pip import Pip3Packages

    result = try_import_module_attribute("pip.Pip3Packages", prefix="pyinfra.facts")

    assert result is Pip3Packages


def test_try_import_module_attribute_preserves_windows_path_in_error():
    with pytest.raises(CliError, match=r"^No such module: D:/non_existing_script\.py$"):
        try_import_module_attribute("D:/non_existing_script.py")

    with pytest.raises(CliError, match=r"^No such module: D:\\non_existing_script\.py$"):
        try_import_module_attribute(r"D:\non_existing_script.py")


def test_try_import_module_attribute_ignores_invalid_module_paths(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("pyinfra_cli.util.find_spec", calls.append)
    for path in ("../dir/inv.py", ".hidden", "foo..bar", "dir/inv.py", r"dir\inv.py"):
        assert try_import_module_attribute(path, raise_for_none=False) is None
    assert calls == []
