import inspect
import os
import tempfile
from io import BytesIO, StringIO
from types import SimpleNamespace
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from jinja2 import DictLoader, Undefined

from pyinfra.api.state import State
from pyinfra.api.util import (
    PYINFRA_INSTALL_DIR,
    format_exception,
    get_caller_frameinfo,
    get_operation_order_from_stack,
    get_file_io,
    get_template,
    try_int,
)


class TestApiUtil(TestCase):
    def test_try_int_number(self):
        assert try_int("1") == 1

    def test_try_int_fail(self):
        assert try_int("hello") == "hello"

    def test_get_caller_frameinfo(self):
        def _get_caller_frameinfo():
            return get_caller_frameinfo()

        frame = inspect.currentframe()
        assert frame is not None
        frameinfo = _get_caller_frameinfo()
        assert frameinfo.lineno == frame.f_lineno - 1  # called by the line above

    def test_format_exception(self):
        exception = Exception("I am a message", 1)
        assert format_exception(exception) == "Exception('I am a message', 1)"


def test_template_registrations_and_imports():
    options = {
        "loader": DictLoader({"child": "{{ label(value)|shout }}:{{ value is positive }}"}),
    }
    filters = {"shout": str.upper}
    globals_ = {"label": str, "value": 3}
    tests = {"positive": lambda value: value > 0}
    template = get_template(
        StringIO('{% import "child" as child without context %}{{ child }}:{{ [1, 2]|length }}'),
        options,
        filters,
        globals_,
        tests,
    )
    assert template.render() == "3:True:2"
    assert "loader" in options
    assert filters == {"shout": str.upper}
    assert globals_ == {"label": str, "value": 3}
    assert set(tests) == {"positive"}
    assert template.render(value=-1) == "3:True:2"  # import without context uses globals


def test_template_environment_defaults_can_be_overridden():
    template = get_template(
        StringIO("{{ missing }}\n"), {"undefined": Undefined, "keep_trailing_newline": False}
    )
    assert template.render() == ""


def test_template_loader_registers_before_loading():
    options = {"loader": DictLoader({"custom.j2": "{{ value|shout }}:{{ value is string }}"})}
    for value in ("first", "second"):
        template = get_template(
            "custom.j2",
            options,
            jinja_filters={"shout": str.upper},
            jinja_globals={"value": value},
            jinja_tests={"string": lambda value: False},
        )
        assert template.render() == f"{value.upper()}:False"
    assert "loader" in options


def test_template_cache_isolates_customizations(tmp_path):
    source = tmp_path / "template.j2"
    source.write_text("{{ value|upper }}:{{ value is string }}")
    filename = str(source)
    default = get_template(filename)
    assert default.render(value="hello") == "HELLO:True"
    for result in ("first", "second"):
        custom = get_template(
            filename,
            jinja_filters={"upper": lambda value: value[0]},
            jinja_globals={"value": [result]},
            jinja_tests={"string": lambda value: False},
        )
        assert custom.render() == f"{result}:False"
    assert get_template(filename) is default
    assert default.render(value="hello") == "HELLO:True"


def test_template_cache_isolates_environment_options(tmp_path):
    source = tmp_path / "options.j2"
    source.write_text("[[ value ]]\n")
    filename = str(source)
    assert (
        get_template(
            filename,
            {
                "variable_start_string": "[[",
                "variable_end_string": "]]",
                "keep_trailing_newline": False,
            },
        ).render(value="custom")
        == "custom"
    )
    assert get_template(filename).render(value="default") == "[[ value ]]\n"


class TestGetOperationOrderFromStack(TestCase):
    # user deploy (line 2) -> user helper (line 4) -> pyinfra internals -> function
    default_files = (
        (f"{PYINFRA_INSTALL_DIR}/internal.py", "def internal(s):\n    return get_order(s)"),
        ("/deploys/helper.py", "\n\ndef helper(s):\n    return internal(s)"),
        ("/deploys/deploy.py", "def deploy(s):\n    return helper(s)"),
    )

    def _get_order(self, deploy_filename, files=default_files):
        namespace = {"get_order": get_operation_order_from_stack}
        for filename, code in files:
            exec(compile(code, filename, "exec"), namespace)

        state = SimpleNamespace(current_deploy_filename=deploy_filename, current_op_file_number=7)
        return namespace["deploy"](cast(State, state))

    def test_lines_from_the_deploy_file_without_pyinfra_frames(self):
        with patch("pyinfra.is_cli", True):
            assert self._get_order("/deploys/deploy.py") == [7, 2, 4]

    def test_no_file_number_outside_of_cli_mode(self):
        with patch("pyinfra.is_cli", False):
            assert self._get_order("/deploys/deploy.py") == [2, 4]

    def test_deploy_file_not_in_stack(self):
        with patch("pyinfra.is_cli", True):
            assert self._get_order("/deploys/missing.py") == [7]

    def test_multi_line_call_uses_its_first_line(self):
        code = "def deploy(s):\n    return get_order(\n        s,\n    )"
        with patch("pyinfra.is_cli", True):
            order = self._get_order("/deploys/deploy.py", [("/deploys/deploy.py", code)])
        assert order == [7, 2]

    def test_deploy_file_twice_in_stack_uses_the_outer_one(self):
        files = [
            ("/deploys/helper.py", "\n\n\ndef helper(s):\n    return inner(s)"),
            (
                "/deploys/deploy.py",
                "def inner(s):\n    return get_order(s)\n\ndef deploy(s):\n    return helper(s)",
            ),
        ]
        with patch("pyinfra.is_cli", True):
            assert self._get_order("/deploys/deploy.py", files) == [7, 5, 5, 2]

    def test_recursion_adds_a_line_for_each_level(self):
        code = (
            "def deploy(s, depth=2):\n"
            "    if depth:\n"
            "        return deploy(s, depth - 1)\n"
            "    return get_order(s)"
        )
        with patch("pyinfra.is_cli", True):
            order = self._get_order("/deploys/deploy.py", [("/deploys/deploy.py", code)])
        assert order == [7, 3, 3, 4]

    def test_no_deploy_file_keeps_all_user_lines(self):
        with patch("pyinfra.is_cli", True):
            order = self._get_order(None)

        # The lines of the test runner come first, as nothing marks the start of the deploy
        assert order[0] == 7
        assert len(order) > 3
        assert order[-2:] == [2, 4]

    def test_source_files_are_not_looked_up(self):
        # Source lookups for every frame made this most of the prepare time
        error = AssertionError("source lookup")
        with (
            patch("pyinfra.is_cli", True),
            patch("inspect.getsourcefile", side_effect=error),
            patch("inspect.findsource", side_effect=error),
            patch("linecache.getlines", side_effect=error),
        ):
            order = self._get_order("/deploys/deploy.py")

        assert order == [7, 2, 4]


class TestApiUtilFileIO(TestCase):
    def test_get_file_io_stringio_to_string(self):
        file = StringIO("some string")

        with get_file_io(file, mode="r") as f:
            data = f.read()

        assert isinstance(data, str)
        assert data == "some string"

    def test_get_file_io_stringio_to_bytes(self):
        file = StringIO("some string")

        with get_file_io(file) as f:
            data = f.read()

        assert isinstance(data, bytes)
        assert data == b"some string"

    def test_get_file_io_bytesio_to_bytes(self):
        file = BytesIO(b"some string")

        with get_file_io(file) as f:
            data = f.read()

        assert isinstance(data, bytes)
        assert data == b"some string"

    def test_get_file_io_bytesio_to_string(self):
        file = BytesIO(b"some string")

        with get_file_io(file, mode="r") as f:
            data = f.read()

        assert isinstance(data, str)
        assert data == "some string"

    def test_get_file_io_filename_to_string_is_utf8(self):
        text = "café (◕‿◕✿) 🆔"
        with tempfile.NamedTemporaryFile("wb", delete=False) as file:
            file.write(text.encode("utf-8"))

        try:
            with get_file_io(file.name, mode="r") as f:
                data = f.read()
        finally:
            os.unlink(file.name)

        assert data == text

    def test_get_file_io_binary_write_into_stringio(self):
        # A binary writer (a command's raw stdout) landing in a text destination.
        file = StringIO("stale")

        with get_file_io(file, mode="wb") as f:
            f.write(b"h\xc3\xa9")

        assert file.getvalue() == "hé"

    def test_get_file_io_failed_binary_write_leaves_stringio_intact(self):
        file = StringIO("stale")

        with self.assertRaises(RuntimeError):
            with get_file_io(file, mode="wb") as f:
                f.write(b"partial")
                raise RuntimeError()

        assert file.getvalue() == "stale"

    def test_get_file_io_invalid_utf8_leaves_stringio_intact(self):
        # Decoding must fail before the destination is truncated.
        file = StringIO("stale")

        with self.assertRaises(UnicodeDecodeError):
            with get_file_io(file, mode="wb") as f:
                f.write(b"\xff")

        assert file.getvalue() == "stale"


class TestGetTemplateLoader(TestCase):
    def test_get_template_uses_custom_loader_search_path(self):
        import os
        import tempfile

        import jinja2

        from pyinfra.api.util import TEMPLATES, get_template

        TEMPLATES.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "fstab")
            with open(path, "w", encoding="utf-8") as f:
                f.write("device {{ mount }}\n")

            # Name is not a path under cwd; the loader must find it.
            template = get_template("fstab", {"loader": jinja2.FileSystemLoader([tmp])})
            assert template.render(mount="/") == "device /\n"

    def test_get_template_still_reads_an_existing_file_path(self):
        import os
        import tempfile

        from pyinfra.api.util import TEMPLATES, get_template

        TEMPLATES.clear()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "motd.j2")
            with open(path, "w", encoding="utf-8") as f:
                f.write("hello {{ name }}")

            template = get_template(path)
            assert template.render(name="world") == "hello world"

    def test_get_template_prefers_existing_path_over_loader_search(self):
        import os
        import tempfile

        import jinja2

        from pyinfra.api.util import TEMPLATES, get_template

        TEMPLATES.clear()
        with tempfile.TemporaryDirectory() as tmp:
            existing = os.path.join(tmp, "motd.j2")
            with open(existing, "w", encoding="utf-8") as f:
                f.write("from-file")
            search = os.path.join(tmp, "search")
            os.mkdir(search)
            with open(os.path.join(search, "motd.j2"), "w", encoding="utf-8") as f:
                f.write("from-loader")

            # Existing path is still read directly so include/extends loaders keep working.
            template = get_template(existing, {"loader": jinja2.FileSystemLoader([search])})
            assert template.render() == "from-file"
