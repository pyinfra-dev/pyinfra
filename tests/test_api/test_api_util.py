import inspect
import os
import tempfile
from io import BytesIO, StringIO
from unittest import TestCase

from pyinfra.api.util import format_exception, get_caller_frameinfo, get_file_io, try_int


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
