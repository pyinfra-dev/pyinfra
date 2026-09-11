from __future__ import annotations

import shlex
from collections.abc import Callable
from contextvars import copy_context
from inspect import getfullargspec, iscoroutine
from string import Formatter
from typing import IO, TYPE_CHECKING, Any

from typing_extensions import Unpack, override

from pyinfra import logger
from pyinfra.context import LocalContextObject, ctx_config, ctx_host

from .arguments import ConnectorArguments
from .concurrency import run_coroutine
from .hiddenvalue import HiddenValue

if TYPE_CHECKING:
    from pyinfra.api.host import Host
    from pyinfra.api.state import State


def make_formatted_string_command(string: str, *args, **kwargs) -> StringCommand:
    """
    Helper function that takes a shell command or script as a string, splits it
    using ``shlex.split`` and then formats each bit, returning a ``StringCommand``
    instance with each bit.

    Useful to enable string formatted commands/scripts, for example:

    .. code:: python

        curl_command = make_formatted_string_command(
            'curl -sSLf {0} -o {1}',
            QuoteString(src),
            QuoteString(dest),
        )
    """

    formatter = Formatter()
    string_bits: list[object] = []

    for bit in shlex.split(string):
        token_bits = []
        for item in formatter.parse(bit):
            if item[0]:
                token_bits.append(item[0])
            if item[1]:
                value, _ = formatter.get_field(item[1], args, kwargs)
                token_bits.append(value)
        if len(token_bits) == 1:
            string_bits.append(token_bits[0])
        elif len(token_bits) > 1:
            string_bits.append(StringCommand(*token_bits, _separator=""))

    return StringCommand(*string_bits)


class MaskString(str):
    def __new__(cls, s):
        logger.warning("MaskString is deprecated please switch to HiddenValue")
        return super().__new__(cls, s)


class QuoteString:
    obj: str | StringCommand | HiddenValue

    def __init__(self, obj: str | StringCommand | HiddenValue):
        self.obj = obj

    @override
    def __repr__(self) -> str:
        return f"QuoteString({self.obj})"


class PyinfraCommand:
    connector_arguments: ConnectorArguments

    def __init__(self, **arguments: Unpack[ConnectorArguments]):
        self.connector_arguments = arguments

    @override
    def __eq__(self, other) -> bool:
        if isinstance(other, self.__class__) and repr(self) == repr(other):
            return True
        return False

    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        raise NotImplementedError


class StringCommand(PyinfraCommand):
    def __init__(
        self,
        *bits,
        _separator=" ",
        **arguments: Unpack[ConnectorArguments],
    ):
        super().__init__(**arguments)
        self.bits = bits
        self.separator = _separator

    @override
    def __str__(self) -> str:
        return self.get_masked_value()

    @override
    def __repr__(self) -> str:
        return f"StringCommand({self.get_masked_value()})"

    def _get_all_bits(self, bit_accessor, *, unmask=False):
        all_bits = []

        for bit in self.bits:
            quote = False
            if isinstance(bit, QuoteString):
                quote = True
                bit = bit.obj

            if isinstance(bit, StringCommand):
                bit = bit_accessor(bit)

            if unmask:
                if isinstance(bit, HiddenValue):
                    bit = bit.unmask()
            else:
                if isinstance(bit, MaskString):
                    bit = "*MASKED*"

            if not isinstance(bit, str):
                bit = f"{bit}"

            if quote:
                bit = shlex.quote(bit)

            all_bits.append(bit)

        return all_bits

    def get_raw_value(self) -> str:
        return self.separator.join(
            self._get_all_bits(lambda bit: bit.get_raw_value(), unmask=True),
        )

    def get_masked_value(self) -> str:
        return self.separator.join(self._get_all_bits(lambda bit: bit.get_masked_value()))

    @override
    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        command_arguments: ConnectorArguments = self.connector_arguments.copy()
        if "_stdin" in connector_arguments:
            # `_run_host_op` already merged and normalized the command payload for this
            # host; do not overwrite it with the raw generator/stream on the command.
            command_arguments.pop("_stdin", None)
        elif "_stdin" in command_arguments:
            from pyinfra.connectors.util import prepare_stdin_for_host

            command_arguments["_stdin"] = prepare_stdin_for_host(state, command_arguments["_stdin"])
        connector_arguments.update(command_arguments)

        return host.run_shell_command(
            self,
            print_output=state.print_output,
            print_input=state.print_input,
            **connector_arguments,
        )


class FileUploadCommand(PyinfraCommand):
    def __init__(
        self,
        src: str | IO,
        dest: str,
        remote_temp_filename=None,
        **kwargs: Unpack[ConnectorArguments],
    ):
        super().__init__(**kwargs)
        self.src = src
        self.dest = dest
        self.remote_temp_filename = remote_temp_filename

    @override
    def __repr__(self):
        return f"FileUploadCommand({self.src}, {self.dest})"

    @override
    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        connector_arguments.update(self.connector_arguments)

        return host.put_file(
            self.src,
            self.dest,
            remote_temp_filename=self.remote_temp_filename,
            print_output=state.print_output,
            print_input=state.print_input,
            **connector_arguments,
        )


class FileDownloadCommand(PyinfraCommand):
    def __init__(
        self,
        src: str,
        dest: str | IO,
        remote_temp_filename=None,
        **kwargs: Unpack[ConnectorArguments],
    ):
        super().__init__(**kwargs)
        self.src = src
        self.dest = dest
        self.remote_temp_filename = remote_temp_filename

    @override
    def __repr__(self):
        return f"FileDownloadCommand({self.src}, {self.dest})"

    @override
    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        connector_arguments.update(self.connector_arguments)

        return host.get_file(
            self.src,
            self.dest,
            remote_temp_filename=self.remote_temp_filename,
            print_output=state.print_output,
            print_input=state.print_input,
            **connector_arguments,
        )


class FunctionCommand(PyinfraCommand):
    def __init__(
        self,
        function: Callable,
        args,
        func_kwargs,
        *,
        allow_no_change: bool = False,
        **kwargs: Unpack[ConnectorArguments],
    ):
        super().__init__(**kwargs)
        self.function = function
        self.args = args
        self.kwargs = func_kwargs
        self.allow_no_change = allow_no_change

    @override
    def __repr__(self):
        return f"FunctionCommand({self.function.__name__}, {self.args}, {self.kwargs})"

    def _call(self, *args, **kwargs) -> Any:
        result = self.function(*args, **kwargs)
        if iscoroutine(result):
            result = run_coroutine(result)
        return result

    @override
    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        argspec = getfullargspec(self.function)
        if "state" in argspec.args and "host" in argspec.args:
            return self._call(state, host, *self.args, **self.kwargs)

        # If we're already running inside a host context (ie a nested callback) just execute
        # the function directly, replacing the context would break the local host object.
        if isinstance(host, LocalContextObject):
            result = self._call(*self.args, **self.kwargs)
            return result if self.allow_no_change else None

        def execute_function() -> Any:
            with ctx_config.use(state.config.copy()):
                with ctx_host.use(host):
                    return self._call(*self.args, **self.kwargs)

        result = copy_context().run(execute_function)
        return result if self.allow_no_change else None


class RsyncCommand(PyinfraCommand):
    def __init__(self, src: str, dest: str, flags, **kwargs: Unpack[ConnectorArguments]):
        super().__init__(**kwargs)
        self.src = src
        self.dest = dest
        self.flags = flags

    @override
    def __repr__(self):
        return f"RsyncCommand({self.src}, {self.dest}, {self.flags})"

    @override
    def execute(self, state: State, host: Host, connector_arguments: ConnectorArguments):
        return host.rsync(
            self.src,
            self.dest,
            self.flags,
            print_output=state.print_output,
            print_input=state.print_input,
            **connector_arguments,
        )
