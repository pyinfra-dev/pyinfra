from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from errno import EPIPE
from getpass import getpass
from io import TextIOBase
from queue import Queue
from typing import Any, TYPE_CHECKING, TypeGuard

import gevent
from gevent.lock import RLock
from gevent.subprocess import PIPE, Popen, TimeoutExpired

from pyinfra import logger
from pyinfra.api import HiddenValue, QuoteString, StringCommand
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.output import echo, format_text
from pyinfra.api.util import memoize

if TYPE_CHECKING:
    from pyinfra.api.arguments import ConnectorArguments, StdinPayload, StdoutSink
    from pyinfra.api.host import Host
    from pyinfra.api.state import State


# Chunk size used when streaming binary `_stdin` payloads and `_stdout` sinks.
STDIN_CHUNK_SIZE = 64 * 1024
STDOUT_CHUNK_SIZE = 64 * 1024

SUDO_ASKPASS_ENV_VAR = "PYINFRA_SUDO_PASSWORD"
SU_ASKPASS_ENV_VAR = "PYINFRA_SU_PASSWORD"

SUDO_OUTPUT_PREFIXES = ("sudo:", "sudo-rs:")

# Lines printed by `sudo -n` in the C locale when it needs a password to continue.
# - sudo (Todd C. Miller's): "sudo: a password is required"
# - sudo-rs (Trifecta Tech): "sudo-rs: interactive authentication is required" (older)
#   or "sudo: interactive authentication is required" (>= 0.2.13, Ubuntu 26.04+)
#   https://github.com/trifectatechfoundation/sudo-rs (default sudo on Ubuntu 25.10+)
SUDO_PASSWORD_REQUIRED_LINES = (
    "sudo: a password is required",
    "sudo-rs: interactive authentication is required",
    "sudo: interactive authentication is required",
)


ASKPASS_COMMAND = r"""
temp=$(mktemp "${{TMPDIR:={0}}}/pyinfra-sudo-askpass-XXXXXXXXXXXX")
cat >"$temp"<<'__EOF__'
#!/bin/sh
marker="$0.${{PPID}}.called"
if [ -f "$marker" ]; then
    rm -f "$marker"
    echo "sudo: 1 incorrect password attempt" >&2
    exit 1
fi
touch "$marker"
(
    while kill -0 "$PPID" 2>/dev/null; do
        sleep 1
    done
    rm -f "$marker"
) </dev/null >/dev/null 2>&1 &
printf '%s\n' "${1}"
__EOF__
chmod 755 "$temp"
echo "$temp"
"""

# Printed (in English, whatever the remote locale) by the askpass script above when sudo asks
# for the password a second time, meaning the first one was wrong.
SUDO_ASKPASS_INCORRECT_PASSWORD_LINE = "sudo: 1 incorrect password attempt"


def run_local_process(
    command: str,
    stdin: StdinPayload | None = None,
    timeout: int | None = None,
    print_output: bool = False,
    print_prefix: str = "",
    stdout_sink: StdoutSink | None = None,
) -> tuple[int, CommandOutput]:
    process = Popen(command, shell=True, stdout=PIPE, stderr=PIPE, stdin=PIPE)

    assert process.stdout is not None
    assert process.stderr is not None
    assert process.stdin is not None

    try:
        combined_output = read_output_buffers(
            process.stdout,
            process.stderr,
            timeout=timeout,
            print_output=print_output,
            print_prefix=print_prefix,
            stdout_sink=stdout_sink,
            stdin_buffer=process.stdin,
            stdin=stdin,
        )

        logger.debug("--> Waiting for exit status...")
        process.wait()
        logger.debug("--> Command exit status: %i", process.returncode)

        return process.returncode, combined_output
    except BaseException:
        # In particular, a failed stdout sink stops draining the pipe. Terminate the child
        # before re-raising, or it may block forever writing to the now-undrained pipe.
        try:
            process.terminate()
        except OSError:
            pass

        try:
            process.wait(timeout=1)
        except TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            process.wait()

        raise
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.stdout.close()
        process.stderr.close()


# Command output buffer handling
#


@dataclass
class OutputLine:
    buffer_name: str
    line: str


@dataclass
class CommandOutput:
    combined_lines: list[OutputLine]

    def __iter__(self):
        yield from self.combined_lines

    @property
    def output_lines(self) -> list[str]:
        return [line.line for line in self.combined_lines]

    @property
    def output(self) -> str:
        return "\n".join(self.output_lines)

    @property
    def stdout_lines(self) -> list[str]:
        return [line.line for line in self.combined_lines if line.buffer_name == "stdout"]

    @property
    def stdout(self) -> str:
        return "\n".join(self.stdout_lines)

    @property
    def stderr_lines(self) -> list[str]:
        return [line.line for line in self.combined_lines if line.buffer_name == "stderr"]

    @property
    def stderr(self) -> str:
        return "\n".join(self.stderr_lines)


def read_buffer(
    name: str,
    io: Iterable,
    output_queue: Queue[OutputLine],
    print_output=False,
    print_func=None,
) -> None:
    """
    Reads a file-like buffer object into lines and optionally prints the output.
    """

    def _print(line):
        if print_func:
            line = print_func(line)

        echo(line, err=True)

    for line in io:
        # Handle local Popen shells returning list of bytes, not strings
        if not isinstance(line, str):
            line = line.decode("utf-8")

        line = line.rstrip("\n")
        output_queue.put(OutputLine(name, line))

        if print_output:
            _print(line)


def _write_all_to_sink(sink: Any, data: bytes) -> None:
    """
    Write every byte of ``data`` to a sink.

    ``shutil.copyfileobj`` ignores the return value of ``write``; a short write from a
    non-blocking or raw stream would silently truncate the output. Loop until the sink
    accepts the whole chunk, and fail loudly if it makes no progress.
    """
    offset = 0
    length = len(data)
    while offset < length:
        written = sink.write(data[offset:])
        if written is None or written == 0:
            raise PyinfraError(
                "Cannot write to `_stdout`: the sink is non-blocking or made no progress.",
            )
        if written < 0 or written > length - offset:
            raise PyinfraError(f"Invalid `_stdout` sink write count: {written!r}")
        offset += written


def copy_stream_to_sink(source: Any, sink: Any) -> None:
    """Copy a binary source into a ``_stdout`` sink, handling partial writes."""
    while True:
        chunk = source.read(STDOUT_CHUNK_SIZE)
        if not chunk:
            return
        _write_all_to_sink(sink, chunk)


def read_output_buffers(
    # Duck typed file objects: connectors hand us paramiko channel files and gevent file
    # objects, which are file-like but are not `IO[bytes]`.
    stdout_buffer: Any,
    stderr_buffer: Any,
    timeout: int | None = None,
    print_output: bool = False,
    print_prefix: str = "",
    stdout_sink: StdoutSink | None = None,
    stdin_buffer: Any | None = None,
    stdin: StdinPayload | None = None,
) -> CommandOutput:
    """
    Drive a command's three streams until it closes its output.

    + param stdin_buffer: the command's stdin, closed once ``stdin`` is written (or at once
      when there is no payload), so the command sees EOF.
    + param stdin: the ``_stdin`` payload, written concurrently with the output readers - a
      command that emits output while consuming its input must not deadlock on a full pipe.
    """

    output_queue: Queue[OutputLine] = Queue()

    stdin_writer: gevent.Greenlet | None = None
    if stdin_buffer is not None:
        if stdin is None:
            stdin_buffer.close()
        else:
            stdin_writer = gevent.spawn(write_stdin, stdin, stdin_buffer)

    # Iterate through outputs to get an exit status and generate desired list
    # output, done in two greenlets so stdout isn't printed before stderr. Not
    # attached to state.pool to avoid blocking it with 2x n-hosts greenlets.
    if stdout_sink is not None:
        # Arbitrary bytes cannot be decoded into lines, so stream stdout out untouched
        # and leave it out of the returned output. stderr is still captured as text so
        # that errors remain reportable.
        stdout_reader = gevent.spawn(copy_stream_to_sink, stdout_buffer, stdout_sink)
    else:
        stdout_reader = gevent.spawn(
            read_buffer,
            "stdout",
            stdout_buffer,
            output_queue,
            print_output=print_output,
            print_func=lambda line: f"{print_prefix}{line}",
        )
    stderr_reader = gevent.spawn(
        read_buffer,
        "stderr",
        stderr_buffer,
        output_queue,
        print_output=print_output,
        print_func=lambda line: f"{print_prefix}{format_text(line, 'red')}",
    )

    workers: list[gevent.Greenlet] = [stdout_reader, stderr_reader]
    if stdin_writer is not None:
        workers.insert(0, stdin_writer)

    # A failed worker must wake the wait below: the failing stdin writer or stdout sink
    # stops draining its pipe, and a command that keeps running would leave the peer
    # readers blocked until it exits (or forever without a timeout). Kill the peers so
    # gevent.wait returns and the real exception is raised.
    def _kill_peers_on_failure(worker: gevent.Greenlet) -> None:
        if worker.exception is not None:
            gevent.killall([peer for peer in workers if peer is not worker])

    if stdin_writer is not None:
        stdin_writer.link(_kill_peers_on_failure)

    if stdout_sink is not None:
        stdout_reader.link(_kill_peers_on_failure)

    # Wait on output, with our timeout (or None)
    finished = gevent.wait(workers, timeout=timeout)

    # gevent.wait returns the greenlets that *finished*, not the ones that succeeded. A
    # failed stdin write (unreadable payload) or sink write (disk full, closed file) leaves
    # the command with a truncated stream, so it must win over a successful exit status or
    # over the timeout below.
    for worker in (stdin_writer, stdout_reader if stdout_sink is not None else None):
        if worker is not None and worker.exception is not None:
            gevent.killall(workers)

            raise worker.exception

    # Timeout doesn't raise an exception, but gevent.wait returns the greenlets
    # which did complete. So if any hasn't completed, we kill them and fail
    # with a timeout.
    if len(finished) != len(workers):
        gevent.killall(workers)

        raise TimeoutError()

    return CommandOutput(list(output_queue.queue))


# Connector execution control
#


def _sudo_requires_password(host: Host, sudo_user: str | None) -> bool:
    # sudo translates its messages, so rather than matching them in every language ask sudo
    # again with the C locale. The locale only applies to this probe, never to the user's
    # command, and the probe always exits 0 so it doesn't re-enter the sudo retry logic.
    probe_bits: list[str | QuoteString] = ["env", "LC_ALL=C", "sudo", "-n"]
    if sudo_user:
        probe_bits.extend(["-u", QuoteString(sudo_user)])
    probe_bits.extend(["true", "||", "true"])

    _, output = host.run_shell_command(StringCommand(*probe_bits))
    return any(line.strip() in SUDO_PASSWORD_REQUIRED_LINES for line in output.output_lines)


def _should_prompt_for_sudo_password(
    host: Host,
    command_arguments: ConnectorArguments,
    output: CommandOutput,
) -> bool:
    # Look at all lines here in case anything else gets printed, eg in:
    # https://github.com/pyinfra-dev/pyinfra/issues/1292
    lines = [line.line.strip() for line in output.combined_lines]
    if not any(line.startswith(SUDO_OUTPUT_PREFIXES) for line in lines):
        return False

    # Re-running only helps when the command is executed with sudo, otherwise the prompted
    # password cannot be applied and the command just runs (and fails) a second time. Return
    # the failed result so the usual failure handling (fail_hosts, _ignore_errors,
    # --fail-percent) applies: https://github.com/pyinfra-dev/pyinfra/issues/940
    if not command_arguments.get("_sudo"):
        if _sudo_requires_password(host, None):
            logger.warning(
                "%ssudo is asking for a password but the command was not run with "
                "`_sudo`, not re-running it. Run the operation with `_sudo=True` "
                "so the whole command (or script) runs as root.",
                host.print_prefix,
            )
        return False

    if command_arguments.get("_sudo_password"):
        return False

    # A prompted password was passed via askpass so sudo never says it needs one. Re-prompt
    # only when the askpass script reports that it was wrong.
    if host.connector_data.get("prompted_sudo_password"):
        return SUDO_ASKPASS_INCORRECT_PASSWORD_LINE in lines

    return _sudo_requires_password(host, command_arguments.get("_sudo_user"))


# The two retry helpers and `write_stdin` probe their payload at runtime (`hasattr(stdin,
# "read")` and friends) rather than assuming a shape, so their annotations stay loose. The
# contract for callers lives on `StdinPayload` and `StdoutSink` in `pyinfra.api.arguments`.
def _is_stream(payload: Any | None) -> TypeGuard[Any]:
    return payload is not None and hasattr(payload, "read")


def _is_seekable(stream: Any) -> bool:
    return getattr(stream, "seekable", lambda: False)()


def _is_binary_stream(stream: Any) -> bool:
    if isinstance(stream, _ReplayableStdinView):
        return stream.binary
    return not isinstance(stream, TextIOBase) and getattr(stream, "encoding", None) is None


class _SharedSeekableStdin:
    """One seekable source shared by per-host views, positioned once at registration."""

    def __init__(self, stream: Any, position: int):
        self.stream = stream
        self.position = position
        self.lock = RLock()
        self.binary = _is_binary_stream(stream)

    def new_view(self) -> _ReplayableStdinView:
        return _ReplayableStdinView(self)


class _ReplayableStdinView:
    """
    A per-host cursor over a shared seekable stream.

    Each host reads chunks through its own position while the lock makes the underlying
    ``seek`` + ``read`` pair safe across concurrent greenlets. No payload is copied into
    memory or to disk; a retry only rewinds this view.
    """

    def __init__(self, source: _SharedSeekableStdin):
        self._source = source
        self._position = source.position

    @property
    def binary(self) -> bool:
        return self._source.binary

    @property
    def encoding(self) -> str | None:
        return getattr(self._source.stream, "encoding", None)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        with self._source.lock:
            if whence == 0:
                self._source.stream.seek(offset, 0)
            elif whence == 1:
                self._source.stream.seek(self._position, 0)
                self._source.stream.seek(offset, 1)
            elif whence == 2:
                self._source.stream.seek(offset, 2)
            else:
                raise ValueError(f"Unsupported seek whence: {whence}")
            self._position = self._source.stream.tell()
        return self._position

    def read(self, size: int = -1) -> Any:
        with self._source.lock:
            self._source.stream.seek(self._position, 0)
            chunk = self._source.stream.read(size)
            self._position = self._source.stream.tell()
        return chunk

    def readline(self, size: int = -1) -> Any:
        with self._source.lock:
            self._source.stream.seek(self._position, 0)
            if size < 0:
                line = self._source.stream.readline()
            else:
                line = self._source.stream.readline(size)
            self._position = self._source.stream.tell()
        return line

    def __iter__(self) -> _ReplayableStdinView:
        return self

    def __next__(self) -> Any:
        line = self.readline()
        if not line:
            raise StopIteration
        return line


@dataclass
class _StdinEntry:
    source: Any
    payload: Any = None
    shared_stream: _SharedSeekableStdin | None = None


class _StdinPayloadRegistry:
    """
    Make one ``_stdin`` payload safe to use for every host of an operation.

    Iterators are materialized to a tuple once. Seekable streams get an independent view
    per host sharing the original stream, so large payloads remain streamed. A non-seekable
    stream cannot be replayed: using the same one for a second host/operation is refused
    instead of silently sending an empty payload.
    """

    def __init__(self):
        self._entries: dict[int, _StdinEntry] = {}
        self._lock = RLock()

    def prepare(self, stdin: Any) -> Any:
        if stdin is None or isinstance(
            stdin,
            (str, bytes, bytearray, memoryview, list, tuple, _ReplayableStdinView),
        ):
            return stdin

        if isinstance(stdin, Iterator) and not _is_stream(stdin):
            key = id(stdin)
            with self._lock:
                entry = self._entries.get(key)
                if entry is not None and entry.source is stdin:
                    return entry.payload
                payload = tuple(stdin)
                self._entries[key] = _StdinEntry(source=stdin, payload=payload)
                return payload

        if not _is_stream(stdin):
            return stdin

        key = id(stdin)
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None and entry.source is stdin:
                if entry.shared_stream is not None:
                    return entry.shared_stream.new_view()
                raise PyinfraError(
                    "Cannot share a non-seekable `_stdin` stream between multiple hosts or "
                    "operations: it can only be consumed once. Pass `bytes`, a seekable file "
                    "object, or one stream per host."
                )

            if _is_seekable(stdin):
                shared_stream = _SharedSeekableStdin(stdin, stdin.tell())
                self._entries[key] = _StdinEntry(source=stdin, shared_stream=shared_stream)
                return shared_stream.new_view()

            self._entries[key] = _StdinEntry(source=stdin)
            return stdin


def prepare_stdin_for_host(state: State, stdin: Any) -> Any:
    """
    Normalize an operation's ``_stdin`` payload once for all hosts and retries.

    Shared seekable streams are read through per-host views, iterators are materialized
    once, and a non-seekable stream may only be used once. See ``StdinPayload`` in
    ``pyinfra.api.arguments`` for the user-facing contract.
    """

    if stdin is None:
        return None
    registry = getattr(state, "_stdin_payload_registry", None)
    if registry is None:
        registry = _StdinPayloadRegistry()
        setattr(state, "_stdin_payload_registry", registry)
    return registry.prepare(stdin)


def buffer_stdin_for_retry(stdin: Any) -> Any:
    """
    Materialize a one-shot iterator so a retry can send the same lines again.

    A generator is consumed as it is written; a second attempt would read from an
    exhausted iterator and truncate the destination (eg ``cat > dest``). A tuple is
    re-iterable, so buffering it before the first attempt keeps retries honest. Streams
    are left alone: they are rewound by :func:`rewind_stdin_for_retry` instead.

    + param stdin: the payload passed as ``_stdin``, or None.
    """

    if isinstance(stdin, Iterator) and not _is_stream(stdin):
        return tuple(stdin)
    return stdin


def check_stdin_is_rewindable(stdin: Any | None) -> None:
    """
    Raise if a stream ``_stdin`` payload could not be re-sent by a retry.

    String, bytes and sequence payloads are never consumed by an attempt and always pass.

    + param stdin: the payload passed as ``_stdin``, or None.
    """

    if _is_stream(stdin) and not _is_seekable(stdin):
        raise PyinfraError(
            "Cannot retry the command: `_stdin` is a non-seekable stream that an attempt "
            "consumes. Pass `bytes` or a seekable file object."
        )


def get_stdin_position_for_retry(stdin: Any | None) -> int | None:
    """Return the initial cursor for a seekable stream payload, if any."""

    if not _is_stream(stdin) or not _is_seekable(stdin):
        return None

    return stdin.tell()


def rewind_stdin_for_retry(stdin: Any | None, position: int | None = None) -> None:
    """
    Rewind a stream ``_stdin`` payload so a retried command sends the same bytes again.

    A stream that cannot be rewound cannot be re-sent at all, which is an error rather
    than silently sending an empty payload.

    + param stdin: the payload passed as ``_stdin``, or None.
    + param position: the cursor to restore; the start of the stream when not given.
    """

    if not _is_stream(stdin):
        return

    check_stdin_is_rewindable(stdin)
    stdin.seek(position if position is not None else 0)


def get_stdout_position_for_retry(stdout: Any | None) -> int | None:
    """Return the initial cursor for a seekable sink payload, if any."""

    if stdout is None or not _is_seekable(stdout):
        return None

    return stdout.tell()


def reset_stdout_for_retry(stdout: Any | None, position: int | None = None) -> None:
    """
    Roll a ``_stdout`` sink back so a retried command replaces the first attempt's output.

    The sink is truncated at the position it started from rather than at the start of the
    stream: a file opened in append mode, or a buffer positioned after a prefix, keeps
    what was already there.

    + param stdout: the sink passed as ``_stdout``, or None.
    + param position: the cursor to restore and truncate to; the start when not given.
    """

    if stdout is None:
        return

    if not _is_seekable(stdout):
        raise PyinfraError(
            "Cannot retry the command: `_stdout` is a non-seekable sink that already holds "
            "the first attempt's output."
        )

    target = position if position is not None else 0
    stdout.seek(target)
    stdout.truncate(target)


def execute_command_with_sudo_retry(
    host: Host,
    command_arguments: ConnectorArguments,
    execute_command: Callable[..., tuple[int, CommandOutput]],
    stdin: StdinPayload | None = None,
    stdout: StdoutSink | None = None,
) -> tuple[int, CommandOutput]:
    stdin_position = get_stdin_position_for_retry(stdin)
    stdout_position = get_stdout_position_for_retry(stdout)
    return_code, output = execute_command()

    attempts = 0
    max_attempts = 3
    while (
        return_code != 0
        and attempts < max_attempts
        and _should_prompt_for_sudo_password(host, command_arguments, output)
    ):
        # Ask the user for the password and attach it to the host internal connector data
        # for use when executing future commands.
        sudo_password = getpass(f"{host.print_prefix}sudo password: ")
        host.connector_data["prompted_sudo_password"] = sudo_password
        # The first attempt consumed the payload and filled the sink: put both back,
        # or the retry sends an empty stdin (truncating e.g. `cat > dest`) and
        # appends its output to the first attempt's.
        rewind_stdin_for_retry(stdin, stdin_position)
        reset_stdout_for_retry(stdout, stdout_position)
        attempts += 1
        return_code, output = execute_command()

    return return_code, output


def _write_to_stdin_buffer(buffer: Any, data: bytes) -> bool:
    """
    Write a chunk to a command's stdin, returning False once the command has closed it.

    A command that exits before reading all of its input (eg ``false``) closes its stdin
    pipe; the resulting ``BrokenPipeError`` is normal Unix behaviour, not a payload
    failure. Its stderr and exit status report the error instead of a raw traceback.
    """
    try:
        buffer.write(data)
    except OSError as e:
        if isinstance(e, BrokenPipeError) or e.errno == EPIPE:
            return False
        raise
    return True


# Loosely annotated for the same reason: a payload outside `StdinPayload` is diagnosed below,
# with a message naming the offending type, rather than failing as a type error.
def write_stdin(stdin: Any, buffer: Any) -> None:
    """
    Write ``stdin`` to a command's input ``buffer``.

    Text payloads are written line by line, appending a newline to any line missing one; any
    iterable of lines is iterated, so a generator is consumed as it is written. Bytes and binary
    file objects are streamed through verbatim instead, so file contents survive unaltered.

    + param stdin: the payload: text, bytes, bytes-like, or a text/binary file object.
    + param buffer: the binary buffer the command reads stdin from, closed by this function.
    """
    try:
        if isinstance(stdin, (bytes, bytearray, memoryview)):
            _write_to_stdin_buffer(buffer, bytes(stdin))
            return

        # Binary streams are copied in chunks rather than read into memory; text streams
        # (StringIO, open(..., "r"), ...) fall through to the line based handling below.
        # Duck typed, like `get_file_io`: the binary buffers that reach here are not
        # necessarily `io` subclasses - tempfile's wrappers, paramiko's file objects and
        # gevent's file objects all proxy attribute access. Text streams are recognised by
        # `TextIOBase` as well as by `encoding`, because `StringIO` has no `encoding`.
        if _is_stream(stdin) and _is_binary_stream(stdin):
            while True:
                chunk = stdin.read(STDIN_CHUNK_SIZE)
                if not chunk:
                    break
                if not _write_to_stdin_buffer(buffer, chunk):
                    break
            return

        if not stdin:
            # Empty text payload (``""``, ``[]``, ``()``): nothing to send. Unchanged
            # behaviour, made explicit here so that ``b""`` still writes above.
            return

        # Text: a file-like is read through lazily line by line, a bare string is a single line,
        # and anything else iterable is iterated as lines - wrapping the iterable itself would
        # call `endswith` on a generator.
        if _is_stream(stdin):
            lines: Iterable = stdin
        elif isinstance(stdin, str) or not isinstance(stdin, Iterable):
            lines = [stdin]
        else:
            lines = stdin

        for line in lines:
            if not isinstance(line, str):
                # Enforced here rather than by the argument type check, which cannot see inside
                # an arbitrary iterable: a buffer such as `array('B')` passes it, and used to
                # fail here with "no attribute 'endswith'".
                raise PyinfraError(
                    "`_stdin` must be text or bytes: got "
                    f"{type(line).__name__} in the payload. Pass `bytes`, a binary file object, "
                    "or wrap other buffers (eg `array`) in `memoryview()`.",
                )

            if not line.endswith("\n"):
                line = f"{line}\n"
            if not _write_to_stdin_buffer(buffer, line.encode()):
                break
    finally:
        try:
            buffer.close()
        except BrokenPipeError:
            pass


ASKPASS_PATH_KEYS = ("sudo_askpass_path", "su_askpass_path")


def _iter_askpass_cache_keys(host) -> list[str]:
    # Cache keys are either the bare base ("sudo_askpass_path") or the base
    # joined with the resolved temp_dir ("sudo_askpass_path__/tmp"). Match
    # both so cleanup covers every askpass file ever generated for the host.
    return [
        cache_key
        for cache_key in list(host.connector_data.keys())
        for base in ASKPASS_PATH_KEYS
        if cache_key == base or cache_key.startswith(base + "__")
    ]


def remove_any_sudo_askpass_file(host) -> None:
    # Best-effort cleanup: this is called from host.disconnect(), and the
    # connection may already be broken (e.g. after `server.reboot`). Swallow
    # any errors from the remote ``rm`` and still clear the local state so a
    # reconnect will regenerate a fresh askpass file.
    for cache_key in _iter_askpass_cache_keys(host):
        path = host.connector_data.get(cache_key)
        if not path:
            continue
        try:
            wildcard_path = StringCommand(QuoteString(path), ".*.called", _separator="")
            host.run_shell_command(StringCommand("rm", "-f", QuoteString(path), wildcard_path))
        except Exception as e:
            logger.debug("Could not remove askpass file %s: %s", path, e)
        host.connector_data[cache_key] = None


def clear_askpass_cache(host) -> None:
    # Drop every cached askpass path without touching the remote, used after
    # ``server.reboot`` where the previous connection (and therefore any
    # askpass scripts under its temp dir) is gone.
    for cache_key in _iter_askpass_cache_keys(host):
        host.connector_data[cache_key] = None


@memoize
def _show_use_su_login_warning() -> None:
    logger.warning(
        (
            "Using `use_su_login` may not work: "
            "some systems (MacOS, OpenBSD) ignore the flag when executing a command, "
            "use `sudo` + `use_sudo_login` instead."
        ),
    )


def extract_control_arguments(arguments: ConnectorArguments) -> ConnectorArguments:
    control_arguments: ConnectorArguments = {}

    if "_success_exit_codes" in arguments:
        control_arguments["_success_exit_codes"] = arguments.pop("_success_exit_codes")
    if "_timeout" in arguments:
        control_arguments["_timeout"] = arguments.pop("_timeout")
    if "_get_pty" in arguments:
        control_arguments["_get_pty"] = arguments.pop("_get_pty")
    if "_stdin" in arguments:
        control_arguments["_stdin"] = arguments.pop("_stdin")
    if "_stdout" in arguments:
        control_arguments["_stdout"] = arguments.pop("_stdout")

    return control_arguments


def _ensure_sudo_askpass_set_for_host(host: Host, temp_dir: str | None = None) -> str:
    return _ensure_askpass_set_for_host(
        host, "sudo_askpass_path", SUDO_ASKPASS_ENV_VAR, temp_dir=temp_dir
    )


def _ensure_su_askpass_set_for_host(host: Host, temp_dir: str | None = None) -> str:
    return _ensure_askpass_set_for_host(
        host, "su_askpass_path", SU_ASKPASS_ENV_VAR, temp_dir=temp_dir
    )


def _ensure_askpass_set_for_host(
    host: Host, key: str, env_var: str, temp_dir: str | None = None
) -> str:
    # Operation-level _temp_dir (if any) overrides the host-level/global
    # temp directory resolution so `server.shell(..., _temp_dir=X)` places
    # the askpass script under X rather than /tmp. Encoding the resolved
    # temp_dir in the cache key gives every (host, temp_dir) pair its own
    # entry, so switching dirs across calls just misses the cache instead
    # of needing an explicit invalidation step.
    effective_temp_dir = temp_dir or host.get_temp_dir_config()
    cache_key = f"{key}__{effective_temp_dir}"

    cached = host.connector_data.get(cache_key)
    if cached:
        return cached

    ok, output = host.run_shell_command(ASKPASS_COMMAND.format(effective_temp_dir, env_var))

    if not ok:
        raise PyinfraError(f"Failed to create sudo_askpass command: {output.output}")

    if not output.stdout_lines:
        raise PyinfraError(
            f"Failed to create sudo_askpass command: no output produced by command: {output.output}"
        )

    path = output.stdout_lines[0]
    host.connector_data[cache_key] = path
    return path


def make_unix_command_for_host(
    state: State,
    host: Host,
    command: StringCommand,
    **command_arguments,
) -> StringCommand:
    # Operation-level temp directory override, if any. Passed through to the
    # askpass helpers so the generated SUDO_ASKPASS / SU_ASKPASS script lands
    # under the same directory the operation asked for.
    op_temp_dir = command_arguments.get("_temp_dir")

    # Handle sudo password
    if command_arguments.get("_sudo"):
        # If the sudo password is not set in the direct arguments,
        # set it from the connector data value.
        if "_sudo_password" not in command_arguments or not command_arguments["_sudo_password"]:
            command_arguments["_sudo_password"] = host.connector_data.get("prompted_sudo_password")

        # If we know a password is needed, ask for it up front rather than first trying
        # passwordless sudo and prompting on failure.
        if not command_arguments["_sudo_password"] and state.config.USE_SUDO_PASSWORD:
            sudo_password = getpass(f"{host.print_prefix}sudo password: ")
            host.connector_data["prompted_sudo_password"] = sudo_password
            command_arguments["_sudo_password"] = sudo_password

        if command_arguments.get("_sudo_password"):
            command_arguments["_sudo_askpass_path"] = _ensure_sudo_askpass_set_for_host(
                host, temp_dir=op_temp_dir
            )

    # Handle su password
    if command_arguments.get("_su_user"):
        if command_arguments.get("_su_password"):
            command_arguments["_su_askpass_path"] = _ensure_su_askpass_set_for_host(
                host, temp_dir=op_temp_dir
            )

    return make_unix_command(command, **command_arguments)


# Connector command generation
#


def make_unix_command(
    command: StringCommand,
    _env=None,
    _chdir=None,
    _shell_executable="sh",
    # Su config
    _su_user=None,
    _use_su_login=False,
    _su_shell=None,
    _preserve_su_env=False,
    _su_password="",
    _su_askpass_path=None,
    # Sudo config
    _sudo=False,
    _sudo_user=None,
    _use_sudo_login=False,
    _sudo_password="",
    _sudo_askpass_path=None,
    _preserve_sudo_env=False,
    _sudo_set_home=True,
    # Doas config
    _doas=False,
    _doas_user=None,
    # Dzdo config
    _dzdo=False,
    _dzdo_user=None,
    # Retry config (ignored in command generation but passed through)
    _retries=0,
    _retry_delay=0,
    _retry_until=None,
    # Temp dir config (ignored in command generation, used for temp file path generation)
    _temp_dir=None,
) -> StringCommand:
    """
    Builds a shell command with various kwargs.
    """

    if _shell_executable is not None and not isinstance(_shell_executable, str):
        _shell_executable = "sh"

    if _env:
        env_bits: list[str | StringCommand | QuoteString] = ["export"]
        for key, value in _env.items():
            # Quote the whole `key=value` pair so arbitrary values cannot break
            # out into additional shell tokens. Invalid identifiers in `key` will
            # fail safely when the shell rejects the resulting `export` statement.
            env_bits.append(QuoteString(StringCommand(key, value, _separator="=")))
        env_bits.append("&&")
        env_bits.append(command)
        command = StringCommand(*env_bits)

    if _chdir:
        command = StringCommand("cd", QuoteString(_chdir), "&&", command)

    command_bits: list[str | StringCommand | QuoteString] = []

    if _doas:
        command_bits.extend(["doas", "-n"])

        if _doas_user:
            command_bits.extend(["-u", QuoteString(_doas_user)])

    if _dzdo:
        command_bits.extend(["dzdo", "-H", "-n"])

        if _dzdo_user:
            command_bits.extend(["-u", QuoteString(_dzdo_user)])

    if _sudo_password and _sudo_askpass_path:
        command_bits.extend(
            [
                "env",
                StringCommand("SUDO_ASKPASS=", QuoteString(_sudo_askpass_path), _separator=""),
                StringCommand(
                    SUDO_ASKPASS_ENV_VAR,
                    QuoteString(HiddenValue(_sudo_password)),
                    _separator="=",
                ),
            ],
        )

    if _sudo:
        command_bits.append("sudo")

        if _sudo_set_home:
            command_bits.append("-H")

        if _sudo_password:
            command_bits.extend(["-A", "-k"])  # use askpass, disable cache
        else:
            command_bits.append("-n")  # disable prompt/interactivity

        if _use_sudo_login:
            command_bits.append("-i")

        if _preserve_sudo_env:
            command_bits.append("-E")

        if _sudo_user:
            command_bits.extend(("-u", QuoteString(_sudo_user)))

    if _su_user:
        if _su_password and _su_askpass_path:
            command_bits.extend(
                [
                    "env",
                    StringCommand(
                        SU_ASKPASS_ENV_VAR,
                        QuoteString(HiddenValue(_su_password)),
                        _separator="=",
                    ),
                    QuoteString(_su_askpass_path),
                    "|",
                ],
            )

        command_bits.append("su")

        if _use_su_login:
            _show_use_su_login_warning()
            command_bits.append("-l")

        if _preserve_su_env:
            command_bits.append("-m")

        if _su_shell:
            # Resolve the shell via `command -v`, with the user-supplied shell
            # name safely quoted so it cannot inject extra shell syntax.
            command_bits.extend(
                [
                    "-s",
                    StringCommand("$(command -v ", QuoteString(_su_shell), ")", _separator=""),
                ]
            )

        command_bits.extend([QuoteString(_su_user), "-c"])

        if _shell_executable is not None:
            # Quote the whole shell -c 'command' as BSD `su` does not have a shell option
            command_bits.append(
                QuoteString(StringCommand(_shell_executable, "-c", QuoteString(command))),
            )
        else:
            command_bits.append(QuoteString(StringCommand(command)))
    else:
        if _shell_executable is not None:
            command_bits.extend([_shell_executable, "-c", QuoteString(command)])
        else:
            command_bits.extend([command])

    return StringCommand(*command_bits)


def make_win_command(command):
    """
    Builds a windows command with various kwargs.
    """

    # Quote the command as a string
    command = StringCommand(QuoteString(str(command))).get_raw_value()

    return command
