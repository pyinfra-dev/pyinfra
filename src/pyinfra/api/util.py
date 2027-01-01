from __future__ import annotations

import hashlib
from functools import wraps
from hashlib import md5, sha1, sha256
from inspect import currentframe, getframeinfo, stack
from io import BytesIO, StringIO
import os.path
from os import getcwd, stat
from pathlib import Path
from socket import error as socket_error, timeout as timeout_error
from typing import IO, TYPE_CHECKING, Any, cast
from collections.abc import Callable

from jinja2 import Environment, FileSystemLoader, StrictUndefined, Template
from paramiko import SSHException
from typeguard import TypeCheckError, check_type

import pyinfra
from pyinfra import logger
from pyinfra.api.output import format_text

if TYPE_CHECKING:
    from pyinfra.api.host import Host
    from pyinfra.api.state import State, StateOperationMeta
    from pyinfra.connectors.util import CommandOutput

# 64kb chunks
BLOCKSIZE = 65536

# Caches
TEMPLATES: dict[str, Template] = {}
FILE_SHAS: dict[Any, Any] = {}

PYINFRA_INSTALL_DIR = str(Path(__file__).parent.parent)


def get_file_path(state: State, filename: str):
    # These are real local controller paths (state.cwd from getcwd(),
    # current_exec_filename is an actual file), so use the platform-aware
    # pathlib.Path (WindowsPath on Windows, PosixPath elsewhere) rather than
    # forcing posix semantics.
    if Path(filename).is_absolute():
        return filename

    assert state.cwd is not None, "Cannot use `get_file_path` with no `state.cwd` set"
    relative_to = state.cwd

    if state.current_exec_filename and (filename.startswith("./") or filename.startswith(".\\")):
        relative_to = str(Path(state.current_exec_filename).parent)

    return str(Path(relative_to) / filename)


def get_kwargs_str(kwargs: dict[Any, Any]):
    if not kwargs:
        return ""

    items = [
        f"{key}={value}"
        for key, value in sorted(kwargs.items())
        if key not in ("self", "state", "host")
    ]
    return ", ".join(items)


def try_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def memoize(func: Callable[..., Any]):
    @wraps(func)
    def wrapper(*args, **kwargs):
        key = f"{args}{kwargs}"
        if key in wrapper.cache:  # type: ignore[attr-defined]
            return wrapper.cache[key]  # type: ignore[attr-defined]

        value = func(*args, **kwargs)
        wrapper.cache[key] = value  # type: ignore[attr-defined]
        return value

    wrapper.cache = {}  # type: ignore[attr-defined]
    return wrapper


def get_call_location(frame_offset: int = 1):
    frame = get_caller_frameinfo(frame_offset=frame_offset)  # escape *this* function
    relpath = frame.filename

    try:
        # On Windows if pyinfra is on a different drive to the filename here, this will
        # error as there's no way to do relative paths between drives.
        relpath = os.path.relpath(frame.filename)
    except ValueError:
        pass

    return f"line {frame.lineno} in {relpath}"


def get_caller_frameinfo(frame_offset: int = 0):
    # Default frames to look at is 2; one for this function call itself
    # in util.py and one for the caller of this function within pyinfra
    # giving the external call frame (ie end user deploy code).
    frame_shift = 2 + frame_offset

    stack_items = stack()

    frame = stack_items[frame_shift][0]
    info = getframeinfo(frame)

    del stack_items

    return info


def get_operation_order_from_stack(state: State):
    # Walk the frames directly: `inspect.stack` looks up the source of every frame, and this
    # runs for every operation on every host.
    stack_items: list[tuple[str, int]] = []
    frame = currentframe()
    while frame is not None:
        stack_items.append((frame.f_code.co_filename, frame.f_lineno))
        frame = frame.f_back
    stack_items.reverse()

    i = 0
    # Find the *first* occurrence of our deploy file in the reversed stack
    if state.current_deploy_filename:
        for i, (filename, _) in enumerate(stack_items):
            if filename == state.current_deploy_filename:
                break

    # Now generate a list of line numbers *following that file*
    line_numbers = []

    if pyinfra.is_cli:
        line_numbers.append(state.current_op_file_number)

    for filename, lineno in stack_items[i:]:
        if filename.startswith(PYINFRA_INSTALL_DIR):
            continue

        line_numbers.append(lineno)

    return line_numbers


def get_template(
    filename_or_io: str | IO,
    jinja_env_kwargs: dict[str, Any] | None = None,
    jinja_filters: dict[str, Callable[..., Any]] | None = None,
    jinja_globals: dict[str, Any] | None = None,
    jinja_tests: dict[str, Callable[..., Any]] | None = None,
) -> Template:
    """
    Gets a jinja2 ``Template`` object for a filename or IO object. Only filenames
    without custom environment options or registrations are cached.

    If a custom ``loader`` is supplied and ``filename_or_io`` is a template name
    that does not exist as a local path, the loader searches for that name
    (so a ``FileSystemLoader`` search path is honoured). Existing file paths
    and IO objects are still read directly and compiled with ``from_string``.
    """
    loader = (jinja_env_kwargs or {}).get("loader")
    load_by_name = (
        loader is not None
        and isinstance(filename_or_io, str)
        and not os.path.isfile(filename_or_io)
    )
    file_data = None if load_by_name else get_file_io(filename_or_io, mode="r")
    customized = any((jinja_env_kwargs, jinja_filters, jinja_globals, jinja_tests))
    cache_key = None if customized or file_data is None else file_data.cache_key

    if cache_key and cache_key in TEMPLATES:
        return TEMPLATES[cache_key]

    environment_kwargs: dict[str, Any] = {
        "undefined": StrictUndefined,
        "keep_trailing_newline": True,
        "loader": FileSystemLoader(getcwd()),
        **(jinja_env_kwargs or {}),
    }
    environment = Environment(**environment_kwargs)
    environment.filters.update(jinja_filters or {})
    environment.globals.update(jinja_globals or {})
    environment.tests.update(jinja_tests or {})
    if file_data is None:
        return environment.get_template(str(filename_or_io))

    with file_data as file_io:
        template_string = file_io.read()

    template = environment.from_string(template_string)

    if cache_key:
        TEMPLATES[cache_key] = template

    return template


def sha1_hash(string: str) -> str:
    """
    Return the SHA1 of the input string.
    """

    hasher = sha1()
    hasher.update(string.encode("utf-8"))
    return hasher.hexdigest()


def format_exception(e: Exception) -> str:
    return f"{e.__class__.__name__}{e.args}"


def print_host_combined_output(host: Host, output: CommandOutput) -> None:
    for line in output:
        if line.buffer_name == "stderr":
            logger.error(f"{host.print_prefix}{format_text(line.line, 'red')}")
        else:
            logger.error(f"{host.print_prefix}{line.line}")


def log_operation_start(
    op_meta: StateOperationMeta, op_types: list | None = None, prefix: str = ""
) -> None:
    op_types = op_types or []
    if op_meta.global_arguments["_serial"]:
        op_types.append("serial")
    if op_meta.global_arguments["_run_once"]:
        op_types.append("run once")

    args = ""
    if op_meta.args:
        args = f"({', '.join(str(arg) for arg in op_meta.args)})"

    logger.info(
        "{} {} {}".format(
            format_text(
                "{}Starting{}operation:".format(
                    prefix,
                    " {} ".format(", ".join(op_types)) if op_types else " ",
                ),
                "blue",
            ),
            format_text(", ".join(op_meta.names), bold=True),
            args,
        ),
    )


def log_error_or_warning(
    host: Host,
    ignore_errors: bool,
    description: str = "",
    continue_on_error: bool = False,
    exception: Exception | None = None,
) -> None:
    log_func = logger.error
    log_color = "red"
    log_text = "Error: " if description else "Error"

    if ignore_errors:
        log_func = logger.warning
        log_color = "yellow"
        log_text = (
            "Error (ignored, execution continued)" if continue_on_error else "Error (ignored)"
        )
        if description:
            log_text = f"{log_text}: "

    if exception:
        exc = exception.__cause__ or exception
        exc_text = f"{type(exc).__name__}: {exc}"
        log_func(
            f"{host.print_prefix}{format_text(exc_text, log_color)}",
        )

    log_func(
        f"{host.print_prefix}{format_text(log_text, log_color)}{description}",
    )


def log_host_command_error(host: Host, e: Exception, timeout: int | None = 0) -> None:
    if isinstance(e, (TimeoutError, timeout_error)):
        logger.error(
            "{}{}".format(
                host.print_prefix,
                format_text(
                    f"Command timed out after {timeout}s",
                    "red",
                ),
            ),
        )

    elif isinstance(e, (socket_error, SSHException)):
        logger.error(
            "{}{}".format(
                host.print_prefix,
                format_text(
                    f"Command socket/SSH error: {format_exception(e)}",
                    "red",
                ),
            ),
        )

    elif isinstance(e, IOError):
        logger.error(
            "{}{}".format(
                host.print_prefix,
                format_text(
                    f"Command IO error: {format_exception(e)}",
                    "red",
                ),
            ),
        )

    # Still here? Re-raise!
    else:
        raise e


def make_hash(obj):
    """
    Make a hash from an arbitrary nested dictionary, list, tuple or set, used to generate
    ID's for operations based on their name & arguments.
    """

    if isinstance(obj, (set, tuple, list)):
        hash_string = "".join([make_hash(e) for e in obj])

    elif isinstance(obj, dict):
        hash_string = "".join("".join((key, make_hash(value))) for key, value in obj.items())

    else:
        hash_string = (
            # Capture integers first (as 1 == True)
            f"{obj}"
            if isinstance(obj, int)
            # Constants - the values can change between hosts but we should still
            # group them under the same operation hash.
            else (
                "_PYINFRA_CONSTANT"
                if obj in (True, False, None)
                # Plain strings
                else (
                    obj
                    if isinstance(obj, str)
                    # Objects with __name__s
                    else (
                        obj.__name__
                        if hasattr(obj, "__name__")
                        # Objects with names
                        else (
                            obj.name
                            if hasattr(obj, "name")
                            # Repr anything else
                            else repr(obj)
                        )
                    )
                )
            )
        )

    return sha1_hash(hash_string)


class get_file_io:
    """
    Given either a filename or an existing IO object, this context processor
    will open and close filenames, and leave IO objects alone.
    """

    filename_or_io: str | IO[Any]
    mode: str

    _close: bool = False
    _file_io: IO[Any]
    # Text destination of a binary write, filled from the stand-in buffer on exit.
    _text_target: StringIO | None = None

    def __init__(self, filename_or_io: str | IO, mode: str = "rb"):
        if not (
            # Check we can be read
            hasattr(filename_or_io, "read")
            # Or we're a filename
            or isinstance(filename_or_io, str)
        ):
            raise TypeError(
                f"Invalid filename or IO object: {filename_or_io}",
            )

        # Convert any StringIO/BytesIO to the other to match the desired mode
        if isinstance(filename_or_io, StringIO) and mode == "rb":
            filename_or_io.seek(0)
            filename_or_io = BytesIO(filename_or_io.read().encode())
        if isinstance(filename_or_io, BytesIO) and mode == "r":
            filename_or_io.seek(0)
            filename_or_io = StringIO(filename_or_io.read().decode())
        if isinstance(filename_or_io, StringIO) and mode == "wb":
            self._text_target = filename_or_io
            filename_or_io = BytesIO()

        self.filename_or_io = filename_or_io
        self.mode = mode

    def __enter__(self):
        if isinstance(self.filename_or_io, str):
            # Text is UTF-8, whatever the platform's default encoding
            encoding = None if "b" in self.mode else "utf-8"
            file_io = open(self.filename_or_io, self.mode, -1, encoding)
            self._file_io = file_io
            self._close = True
        else:
            file_io = self.filename_or_io

        # Ensure we're at the start of the file
        file_io.seek(0)
        return file_io

    def __exit__(self, type, value, traceback):
        if self._close:
            self._file_io.close()

        # Only a completed write replaces the destination: a failed one leaves it intact.
        if self._text_target is not None and type is None:
            stand_in = cast(BytesIO, self.filename_or_io)
            # Decode first: invalid UTF-8 must raise before the existing value is erased.
            text = stand_in.getvalue().decode()
            self._text_target.seek(0)
            self._text_target.truncate()
            self._text_target.write(text)

    @property
    def cache_key(self):
        # If we're a filename, cache against that - we don't cache in-memory
        # file objects.
        if isinstance(self.filename_or_io, str):
            return self.filename_or_io


def get_file_md5(filename_or_io: str | IO):
    return _get_file_digest(filename_or_io, md5())


def get_file_sha1(filename_or_io: str | IO):
    return _get_file_digest(filename_or_io, sha1())


def get_file_sha256(filename_or_io: str | IO):
    return _get_file_digest(filename_or_io, sha256())


def _get_file_digest(filename_or_io: str | IO, hasher: hashlib._Hash):
    """
    Calculates the hash of a file or file object using a buffer to handle larger files.
    """

    file_data = get_file_io(filename_or_io)
    cache_key = file_data.cache_key
    if cache_key:
        cache_key = f"{cache_key}_{hasher.name}"

    if cache_key and cache_key in FILE_SHAS:
        return FILE_SHAS[cache_key]

    with file_data as file_io:
        buff = file_io.read(BLOCKSIZE)

        while len(buff) > 0:
            if isinstance(buff, str):
                buff = buff.encode("utf-8")

            hasher.update(buff)
            buff = file_io.read(BLOCKSIZE)

    digest = hasher.hexdigest()

    if cache_key:
        FILE_SHAS[cache_key] = digest

    return digest


def get_path_permissions_mode(pathname: str):
    """
    Get the permissions (bits) of a path as an integer.
    """

    mode_octal = oct(stat(pathname).st_mode)
    return int(mode_octal[-3:])


def raise_if_bad_type(
    value: Any,
    type_: type,
    exception: type[Exception],
    message_prefix: str,
):
    try:
        check_type(value, type_)
    except TypeCheckError as e:
        raise exception(f"{message_prefix}: {e}")
