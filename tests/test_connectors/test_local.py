import sys
import tempfile
from array import array
from io import BytesIO, StringIO
from subprocess import PIPE
from unittest import TestCase
from unittest.mock import MagicMock, call, mock_open, patch

import gevent
from gevent.subprocess import Popen

from pyinfra.api import Config, HiddenValue, State, StringCommand
from pyinfra.api.connect import connect_all
from pyinfra.api.exceptions import PyinfraError
from pyinfra.connectors.util import CommandOutput, OutputLine, make_unix_command, run_local_process

from ..util import make_inventory


class FailingSink:
    """Binary sink whose writes always fail, mimicking a full disk."""

    def write(self, data):
        raise OSError(28, "No space left on device")

    def seekable(self):
        return False


@patch("pyinfra.connectors.local.mkstemp", lambda: (None, "__tempfile__"))
@patch("pyinfra.connectors.local.os.remove", lambda f: None)
@patch("pyinfra.connectors.local.open", mock_open(read_data="test!"), create=True)
@patch("pyinfra.api.util.open", mock_open(read_data="test!"), create=True)
class TestLocalConnector(TestCase):
    def setUp(self):
        self.fake_popen_patch = patch("pyinfra.connectors.util.Popen")
        self.fake_popen_mock = self.fake_popen_patch.start()

    def tearDown(self):
        self.fake_popen_patch.stop()

    def test_connect_all(self):
        inventory = make_inventory(hosts=("@local",))
        state = State(inventory, Config())
        connect_all(state)
        assert len(state.active_hosts) == 1

    def test_connect_host(self):
        inventory = make_inventory(hosts=("@local",))
        state = State(inventory, Config())
        host = inventory.get_host("@local")
        host.connect(reason=True)
        assert len(state.active_hosts) == 0

    def test_run_shell_command(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "echo Šablony"
        self.fake_popen_mock().returncode = 0

        out = host.run_shell_command(command, _stdin="hello", print_output=True)
        assert len(out) == 2

        status, output = out
        assert status is True
        self.fake_popen_mock().stdin.write.assert_called_with(b"hello\n")

        combined_out = host.run_shell_command(
            command,
            _stdin="hello",
            print_output=True,
        )
        assert len(combined_out) == 2

        shell_command = make_unix_command(command).get_raw_value()
        self.fake_popen_mock.assert_called_with(
            shell_command,
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
        )

    @patch("pyinfra.api.output._echo")
    def test_run_shell_command_masked(self, fake_echo):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = StringCommand("echo", HiddenValue("top-secret-stuff"))
        self.fake_popen_mock().returncode = 0

        out = host.run_shell_command(command, print_output=True, print_input=True)
        assert len(out) == 2

        status, output = out
        assert status is True

        self.fake_popen_mock.assert_called_with(
            "sh -c 'echo top-secret-stuff'",
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
        )

        fake_echo.assert_called_with(
            f"{host.print_prefix}>>> sh -c 'echo *MASKED*'",
            err=True,
        )

    def test_run_shell_command_success_exit_codes(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "echo hi"
        self.fake_popen_mock().returncode = 1

        out = host.run_shell_command(command, _success_exit_codes=[1])
        assert len(out) == 2
        assert out[0] is True

    def test_run_shell_command_error(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "echo hi"
        self.fake_popen_mock().returncode = 1

        out = host.run_shell_command(command)
        assert len(out) == 2
        assert out[0] is False

    def test_put_file(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())

        host = inventory.get_host("@local")

        fake_process = MagicMock(returncode=0)
        self.fake_popen_mock.return_value = fake_process

        host.put_file("not-a-file", "not-another-file", print_output=True)

        self.fake_popen_mock.assert_called_with(
            "sh -c 'cp __tempfile__ not-another-file'",
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
        )

    def test_put_file_with_spaces(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())

        host = inventory.get_host("@local")

        fake_process = MagicMock(returncode=0)
        self.fake_popen_mock.return_value = fake_process

        host.put_file("not-a-file", "not another file with spaces", print_output=True)

        self.fake_popen_mock.assert_called_with(
            "sh -c 'cp __tempfile__ '\"'\"'not another file with spaces'\"'\"''",
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
        )

    def test_put_file_error(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())

        host = inventory.get_host("@local")

        fake_process = MagicMock(returncode=1)
        self.fake_popen_mock.return_value = fake_process

        with self.assertRaises(IOError):
            host.put_file("not-a-file", "not-another-file", print_output=True)

    def test_get_file(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())

        host = inventory.get_host("@local")

        fake_process = MagicMock(returncode=0)
        self.fake_popen_mock.return_value = fake_process

        host.get_file("not-a-file", "not-another-file", print_output=True)

        self.fake_popen_mock.assert_called_with(
            "sh -c 'cp not-a-file __tempfile__'",
            shell=True,
            stdout=PIPE,
            stderr=PIPE,
            stdin=PIPE,
        )

    def test_get_file_error(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())

        host = inventory.get_host("@local")

        fake_process = MagicMock(returncode=1)
        self.fake_popen_mock.return_value = fake_process

        with self.assertRaises(IOError):
            host.get_file("not-a-file", "not-another-file", print_output=True)

    def test_write_stdin(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "echo Šablony"
        self.fake_popen_mock().returncode = 0

        host.run_shell_command(command, _stdin=["hello", "abc"], print_output=True)
        self.fake_popen_mock().stdin.write.assert_has_calls(
            [
                call(b"hello\n"),
                call(b"abc\n"),
            ],
        )

    def test_write_stdin_io_object(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "echo Šablony"
        self.fake_popen_mock().returncode = 0

        host.run_shell_command(command, _stdin=StringIO("hello\nabc"), print_output=True)
        self.fake_popen_mock().stdin.write.assert_has_calls(
            [
                call(b"hello\n"),
                call(b"abc\n"),
            ],
        )

    def test_write_stdin_bytes(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "cat > /dest"
        self.fake_popen_mock().returncode = 0

        host.run_shell_command(command, _stdin=b"\x00binary\xffno newline", print_output=True)
        self.fake_popen_mock().stdin.write.assert_called_with(b"\x00binary\xffno newline")

    def test_write_stdin_binary_io_object(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        command = "cat > /dest"
        self.fake_popen_mock().returncode = 0

        payload = b"\x00binary\xffwith\nnewlines\n\x1b"
        host.run_shell_command(command, _stdin=BytesIO(payload), print_output=True)
        self.fake_popen_mock().stdin.write.assert_called_with(payload)

    def test_stdout_sink_streams_raw_bytes(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        payload = b"\x00binary\xffwith\nnewlines\n\x1b"
        self.fake_popen_mock().stdout.read.side_effect = [payload, b""]

        sink = BytesIO()
        status, output = host.run_shell_command("cat /src", _stdout=sink, print_output=True)

        assert status is True
        assert sink.getvalue() == payload
        # Diverted output is not decoded into the command result
        assert output.stdout_lines == []

    def test_stdout_sink_write_error_is_raised(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        self.fake_popen_mock().stdout.read.side_effect = [b"payload", b""]

        # A sink that cannot be written to must fail the command, not report success with a
        # truncated sink.
        with self.assertRaises(OSError):
            host.run_shell_command("cat /src", _stdout=FailingSink(), print_output=True)

    def test_stdout_sink_write_error_is_not_reported_as_a_timeout(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        self.fake_popen_mock().stdout.read.side_effect = [b"payload", b""]

        with self.assertRaises(OSError):
            host.run_shell_command(
                "cat /src",
                _stdout=FailingSink(),
                _timeout=5,
                print_output=True,
            )

    def test_stdout_sink_write_error_does_not_hang_on_a_blocked_reader(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        self.fake_popen_mock().stdout.read.side_effect = [b"payload", b""]

        def _blocking_iter():
            gevent.sleep(30)
            return iter([])

        # A failed sink stops draining stdout, so the stderr reader stays blocked on a
        # command that keeps writing: without killing it the call would hang here.
        self.fake_popen_mock().stderr.__iter__.side_effect = _blocking_iter

        with gevent.Timeout(10):
            with self.assertRaises(OSError):
                host.run_shell_command("cat /src", _stdout=FailingSink(), print_output=True)

    def test_write_stdin_binary_tempfile(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        payload = b"\x00binary\xffwith\nnewlines\n\x1b"

        # Tempfile wrappers are not RawIOBase/BufferedIOBase, but they are binary streams.
        with tempfile.SpooledTemporaryFile(mode="w+b") as spooled:
            spooled.write(payload)
            spooled.seek(0)
            host.run_shell_command("cat > /dest", _stdin=spooled, print_output=True)

        self.fake_popen_mock().stdin.write.assert_called_with(payload)

    def test_write_stdin_named_tempfile(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        payload = b"\x00binary\xffpayload"

        with tempfile.NamedTemporaryFile() as named:
            named.write(payload)
            named.seek(0)
            host.run_shell_command("cat > /dest", _stdin=named, print_output=True)

        self.fake_popen_mock().stdin.write.assert_called_with(payload)

    def test_write_stdin_text_tempfile_keeps_line_handling(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0

        # Text mode tempfiles have an `encoding` and must keep the line based handling.
        with tempfile.SpooledTemporaryFile(mode="w+") as spooled:
            spooled.write("hello")
            spooled.seek(0)
            host.run_shell_command("cat > /dest", _stdin=spooled, print_output=True)

        self.fake_popen_mock().stdin.write.assert_called_with(b"hello\n")

    def test_write_stdin_bytearray_and_memoryview(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0
        payload = b"\x00binary\xffpayload"

        host.run_shell_command("cat > /dest", _stdin=bytearray(payload), print_output=True)
        self.fake_popen_mock().stdin.write.assert_called_with(payload)

        self.fake_popen_mock().stdin.write.reset_mock()
        host.run_shell_command("cat > /dest", _stdin=memoryview(payload), print_output=True)
        self.fake_popen_mock().stdin.write.assert_called_with(payload)

    def test_write_stdin_empty_payloads(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0

        # Empty bytes are a real payload, e.g. truncating a remote file.
        host.run_shell_command("cat > /dest", _stdin=b"", print_output=True)
        self.fake_popen_mock().stdin.write.assert_called_with(b"")

        # The empty *text* payload keeps its historical no-op behaviour.
        self.fake_popen_mock().stdin.write.reset_mock()
        host.run_shell_command("cat > /dest", _stdin="", print_output=True)
        self.fake_popen_mock().stdin.write.assert_not_called()

    def test_write_stdin_generator_of_lines(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0

        # An iterable of lines is iterated: a generator used to be wrapped in a list and have
        # `endswith` called on the generator itself.
        host.run_shell_command(
            "cat > /dest",
            _stdin=(line for line in ["hello", "abc"]),
            print_output=True,
        )
        self.fake_popen_mock().stdin.write.assert_has_calls(
            [
                call(b"hello\n"),
                call(b"abc\n"),
            ],
        )

    def test_write_stdin_rejects_a_non_text_iterable(self):
        inventory = make_inventory(hosts=("@local",))
        State(inventory, Config())
        host = inventory.get_host("@local")

        self.fake_popen_mock().returncode = 0

        # A buffer of non-text items is neither text nor one of the binary forms this argument
        # accepts, and must say so rather than fail on `endswith`.
        with self.assertRaises(PyinfraError) as context:
            host.run_shell_command(
                "cat > /dest",
                _stdin=array("B", b"hi"),
                print_output=True,
            )

        assert "must be text or bytes" in str(context.exception)

    @patch("pyinfra.connectors.util.getpass", return_value="PASSWORD")
    def test_run_shell_command_sudo_retry_buffers_a_generator_stdin(self, fake_getpass):
        inventory = make_inventory(hosts=("@local",))
        state = State(inventory, Config())
        host = inventory.get_host("@local")
        host.init(state)
        # Pretend the askpass script already exists, so the retry does not run an extra
        # local process to create it.
        host.connector_data["sudo_askpass_path__/tmp"] = "/tmp/pyinfra-sudo-askpass"

        attempts = []

        def execute(command, stdin=None, **kwargs):
            if "env LC_ALL=C sudo -n true" in command:
                return 0, CommandOutput([OutputLine("stderr", "sudo: a password is required")])
            attempts.append(list(stdin))
            if len(attempts) == 1:
                return 1, CommandOutput([OutputLine("stderr", "sudo: a password is required")])
            return 0, CommandOutput([])

        with patch("pyinfra.connectors.local.run_local_process", side_effect=execute):
            status, _ = host.run_shell_command(
                "cat > /dest",
                _sudo=True,
                _stdin=(line for line in ["header", "payload"]),
            )

        assert status is True
        # The generator is buffered before it is closed over, so the sudo retry sends
        # the same lines instead of reading from an exhausted iterator.
        assert attempts == [["header", "payload"], ["header", "payload"]]


def run_python(source, **kwargs):
    """
    Run *source* under this interpreter, through the local connector.

    A script file rather than `-c`: the command stays free of shell metacharacters, and it
    quotes the same way under `sh` and `cmd.exe`.
    """
    with tempfile.TemporaryDirectory() as directory:
        path = f"{directory}/script.py"
        with open(path, "w") as handle:
            handle.write(source)

        return run_local_process(f'"{sys.executable}" -u "{path}"', **kwargs)


class TestLocalProcessCleanup(TestCase):
    def test_stdout_sink_error_terminates_and_reaps_process(self):
        processes = []

        def start_process(*args, **kwargs):
            process = Popen(*args, **kwargs)
            processes.append(process)
            return process

        with patch("pyinfra.connectors.util.Popen", side_effect=start_process):
            with self.assertRaises(OSError):
                run_python("while True:\n    print('y')\n", stdout_sink=FailingSink())

        assert len(processes) == 1
        assert processes[0].poll() is not None
        assert processes[0].wait(timeout=1) is not None


class TestLocalProcessStreams(TestCase):
    # Well past the 64 KiB a pipe holds, so a stream nobody drains blocks the peer.
    PAYLOAD = b"x" * (1024 * 1024)

    def test_large_stdin_does_not_deadlock_on_a_chatty_stderr(self):
        # The command floods stderr before reading its input: writing the whole payload
        # before reading any output would block on a full stdin pipe, forever.
        source = (
            "import sys\nsys.stderr.write('e' * 1048576)\nprint(len(sys.stdin.buffer.read()))\n"
        )

        with gevent.Timeout(20):
            return_code, output = run_python(source, stdin=BytesIO(self.PAYLOAD))

        assert return_code == 0
        assert output.stdout.strip() == str(len(self.PAYLOAD))

    def test_large_stdin_streams_into_a_sink(self):
        sink = BytesIO()

        with gevent.Timeout(20):
            return_code, _ = run_local_process("cat", stdin=BytesIO(self.PAYLOAD), stdout_sink=sink)

        assert return_code == 0
        assert sink.getvalue() == self.PAYLOAD

    def test_large_stdout_sink_handles_partial_writes(self):
        class ShortWriteSink:
            def __init__(self):
                self.buffer = bytearray()

            def write(self, data):
                chunk = data[:4096]
                self.buffer.extend(chunk)
                return len(chunk)

        sink = ShortWriteSink()

        with gevent.Timeout(20):
            return_code, _ = run_local_process(
                "cat",
                stdin=BytesIO(self.PAYLOAD),
                stdout_sink=sink,
            )

        assert return_code == 0
        assert bytes(sink.buffer) == self.PAYLOAD

    def test_no_stdin_closes_the_pipe(self):
        # Without a payload the command must still see EOF, or `cat` never exits.
        with gevent.Timeout(20):
            return_code, output = run_local_process("cat")

        assert return_code == 0
        assert output.stdout == ""

    def test_early_exit_keeps_stderr_and_status_when_stdin_is_unread(self):
        # The command exits before reading its input: writing the rest of the payload
        # hits a closed pipe, which must not replace the command's own error.
        source = "import sys\nsys.stderr.write('boom\\n')\nsys.exit(3)\n"

        with gevent.Timeout(20):
            return_code, output = run_python(source, stdin=b"x" * (1024 * 1024))

        assert return_code == 3
        assert output.stderr.strip() == "boom"

    def test_stdin_read_error_is_still_raised(self):
        class UnreadableInput(BytesIO):
            def read(self, size=-1):
                raise OSError(5, "read failed")

        with self.assertRaises(OSError) as context:
            run_local_process("cat", stdin=UnreadableInput(b"payload"))

        assert "read failed" in str(context.exception)

    def test_stdin_read_error_does_not_wait_for_a_running_command(self):
        class UnreadableInput(BytesIO):
            def read(self, size=-1):
                raise OSError(5, "read failed")

        # The command keeps running after its stdin closes: a failed stdin writer must
        # wake the wait and raise at once instead of waiting for the child to exit.
        with gevent.Timeout(2):
            with self.assertRaises(OSError) as context:
                run_python(
                    "import time\ntime.sleep(10)\n",
                    stdin=UnreadableInput(b"payload"),
                )

        assert "read failed" in str(context.exception)
