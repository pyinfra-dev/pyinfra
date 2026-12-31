from __future__ import annotations

from contextlib import AbstractContextManager, contextmanager
from copy import copy
from typing import (
    TYPE_CHECKING,
    Any,
    TypeVar,
    cast,
    overload,
)
from collections.abc import Callable, Generator, Iterable
from uuid import uuid4

from typing_extensions import Unpack, override

from pyinfra import logger
from pyinfra.api.output import format_text
from pyinfra.api.renderable import Diff, OutputBlock
from pyinfra.connectors.base import BaseConnector
from pyinfra.connectors.util import CommandOutput, remove_any_sudo_askpass_file
from pyinfra.context import ctx_config

from .connectors import get_execution_connector
from .exceptions import ConnectError
from .facts import FactBase, ShortFactBase, get_fact
from .util import memoize, sha1_hash

if TYPE_CHECKING:
    from pyinfra.api.arguments import AllArguments
    from pyinfra.api.inventory import Inventory
    from pyinfra.api.state import State

LoopItem = TypeVar("LoopItem")


def extract_callable_datas(
    datas: list[Callable[..., Any] | Any],
) -> Generator[Any, Any, Any]:
    for data in datas:
        # Support for dynamic data, ie @deploy wrapped data defaults where
        # the data is stored on the state temporarily.
        if callable(data):
            data = data()
        yield data


def _condition_list(
    conditions: list[Callable[[], bool]] | Callable[[], bool] | None,
) -> list[Callable[[], bool]]:
    if conditions is None:
        return []
    if callable(conditions):
        return [conditions]
    return list(conditions)


class HostData:
    """
    Combines multiple AttrData's to search for attributes.
    """

    override_datas: dict[str, Any]

    def __init__(self, host: Host, *datas: dict[str, Any] | Callable[[], dict[str, Any]]):
        self.__dict__["host"] = host

        parsed_datas = list(datas)

        # Inject an empty override data so we can assign during deploy
        self.__dict__["override_datas"] = {}
        parsed_datas.insert(0, self.override_datas)

        self.__dict__["datas"] = tuple(parsed_datas)

    def __getattr__(self, key: str) -> Any:
        for data in extract_callable_datas(self.datas):
            try:
                # Take a shallow copy of the object here, we don't want modifications
                # to host.data.<X> to stick, instead setting host.data.<Y> = is the
                # correct way to achieve this (see __setattr__).
                return copy(data[key])
            except KeyError:
                pass

        raise AttributeError(f"Host `{self.host}` has no data `{key}`")

    @override
    def __setattr__(self, key: str, value: Any) -> None:
        self.override_datas[key] = value

    @override
    def __str__(self) -> str:
        return str(self.datas)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}

        # Copy and reverse data objects (such that the first items override
        # the last, matching __getattr__ output).
        datas = list(self.datas)
        datas.reverse()

        for data in extract_callable_datas(datas):
            out.update(data)

        return out


class Host:
    """
    Represents a target host. Thin class that links up to facts and host/group
    data.
    """

    state: State
    connector_cls: type[BaseConnector]
    connector: BaseConnector
    connected: bool = False

    # Current context inside an @operation function (op gen stage)
    in_op: bool = False
    in_callback_op: bool = False
    current_op_hash: str | None = None
    current_op_global_arguments: AllArguments | None = None

    # Current context inside a @deploy function which become part of the op data
    in_deploy: bool = False
    current_deploy_name: str | None = None
    current_deploy_kwargs: AllArguments | None = None

    # @deploy decorator data is a bit different - we need to handle the case
    # where we're evaluating an operation at runtime (current_op_) but also
    # when ordering operations (current_) outside of an operation context.
    current_op_deploy_data: dict[str, Any] | None = None
    current_deploy_data: dict[str, Any] | None = None

    # Current context during operation execution
    executing_op_hash: str | None = None
    nested_executing_op_hash: str | None = None

    loop_position: list[int]

    # Arbitrary data dictionary connectors may use
    connector_data: dict[str, Any]

    def loop(self, iterable: Iterable[LoopItem]) -> Generator[LoopItem, None, None]:
        self.loop_position.append(0)
        for i, item in enumerate(iterable):
            self.loop_position[-1] = i
            yield item
        self.loop_position.pop()

    def __init__(
        self,
        name: str,
        inventory: Inventory,
        groups: list[str],
        connector_cls: type[BaseConnector] | None = None,
    ) -> None:
        if connector_cls is None:
            connector_cls = get_execution_connector("ssh")
        self.inventory: Inventory = inventory
        self.groups: list[str] = groups
        self.connector_cls = connector_cls
        self.name: str = name

        self.loop_position = []

        self.connector_data = {}

        # Append only list of operation hashes as called on this host, used to
        # generate a DAG to create the final operation order.
        self.op_hash_order: list[str] = []

        # Create the (waterfall data: override, host, group, global)
        self.data = HostData(
            self,
            lambda: inventory.get_override_data(),
            lambda: inventory.get_host_data(name),
            lambda: inventory.get_groups_data(groups),
            lambda: inventory.get_data(),
            # @deploy function data are default values, so come last
            self.get_deploy_data,
        )

    def init(self, state: State) -> None:
        self.state = state
        self.connector = self.connector_cls(state, self)

        longest_name_len = max([len(host.name) for host in self.inventory])
        padding_diff = longest_name_len - len(self.name)
        self.print_prefix_padding: str = "".join(" " for _ in range(0, padding_diff))

    @override
    def __str__(self) -> str:
        return f"{self.name}"

    @override
    def __repr__(self) -> str:
        return f"Host({self.name})"

    @property
    def host_data(self) -> dict[str, Any]:
        return self.inventory.get_host_data(self.name)

    @property
    def group_data(self) -> dict[str, Any]:
        return self.inventory.get_groups_data(self.groups)

    def _styled_name(self, *args, **kwargs) -> str:
        # Dim any "@connector/" prefix so the host name stands out.
        name = self.name
        if name.startswith("@") and "/" in name:
            connector, _, rest = name.partition("/")
            return (
                f"{format_text(f'{connector}/', 'bright_black')}"
                f"{format_text(rest, *args, **kwargs)}"
            )
        return format_text(name, *args, **kwargs)

    @property
    def print_prefix(self) -> str:
        if self.nested_executing_op_hash:
            return f"{self._styled_name('cyan', bold=True)} {format_text('nested', 'blue')}{self.print_prefix_padding} "

        return f"{self._styled_name('cyan', bold=True)}{self.print_prefix_padding} "

    def style_print_prefix(self, *args: Any, **kwargs: Any) -> str:
        return f"{self._styled_name(*args, **kwargs)}{self.print_prefix_padding} "

    def log(self, message: str, log_func: Callable[[str], Any] = logger.info) -> None:
        log_func(f"{self.print_prefix}{message}")

    def log_rich(
        self,
        descriptor: OutputBlock,
        log_func: Callable[..., Any] = logger.info,
    ) -> None:
        """Emit a rich-free output descriptor as a single log record.

        The descriptor and this host's name are attached to the record via
        ``extra``; the CLI turns the descriptor into a rich renderable and routes
        it to this host's tree node (or the console in flat mode). Keeping the
        descriptor plain lets the core stay decoupled from any rendering library.
        The record message includes a plain-text fallback for API log handlers.
        """
        log_func(
            f"{self.print_prefix}{descriptor}",
            extra={"pyinfra_rich": descriptor, "pyinfra_host": self.name},
        )

    def log_diff(self, diff_text: str) -> None:
        """Log a whole (plain) diff block for syntax-highlighted rendering."""
        if not diff_text:
            return
        self.log_rich(Diff(diff_text))

    def log_styled(
        self, message: str, log_func: Callable[[str], Any] = logger.info, **kwargs: Any
    ) -> None:
        message_styled = format_text(message, **kwargs)
        self.log(message_styled, log_func=log_func)

    def get_deploy_data(self) -> dict[str, Any]:
        return self.current_op_deploy_data or self.current_deploy_data or {}

    def noop(self, description: str) -> None:
        """
        Log a description for a noop operation.
        """

        handler = logger.info if self.state.print_noop_info else logger.debug
        handler(f"{self.print_prefix}noop: {description}")

    def when(self, condition: Callable[[], bool]) -> AbstractContextManager[None]:
        return self.deploy(
            "",
            cast("AllArguments", {"_if": [condition]}),
            {},
            in_deploy=False,
        )

    def arguments(self, **arguments: Unpack[AllArguments]) -> AbstractContextManager[None]:
        return self.deploy("", arguments, {}, in_deploy=False)

    @contextmanager
    def deploy(
        self,
        name: str,
        kwargs: AllArguments | None,
        data: dict[str, Any] | None,
        in_deploy: bool = True,
    ) -> Generator[None, None, None]:
        """
        Wraps a group of operations as a deploy, this should not be used
        directly, instead use ``pyinfra.api.deploy.deploy``.
        """

        # Handle nested deploy names
        if self.current_deploy_name:
            name = f"{self.current_deploy_name} | {name}"

        # Store the previous values
        old_in_deploy = self.in_deploy
        old_deploy_name = self.current_deploy_name
        old_deploy_kwargs = self.current_deploy_kwargs
        old_deploy_data = self.current_deploy_data
        self.in_deploy = in_deploy

        # Inherit the enclosing block's arguments, the new ones take precedence
        if old_deploy_kwargs:
            conditions = _condition_list(old_deploy_kwargs.get("_if"))
            merged = dict(old_deploy_kwargs)
            if kwargs:
                conditions += _condition_list(kwargs.get("_if"))
                merged.update(kwargs)
            kwargs = cast("AllArguments", merged)
            if conditions:
                kwargs["_if"] = conditions

        # `host.when` / `host.arguments` blocks bring no data of their own, keep the current
        if not in_deploy and not data:
            data = old_deploy_data

        # Set the new values
        self.current_deploy_name = name
        self.current_deploy_kwargs = kwargs
        self.current_deploy_data = data
        logger.debug(
            "Starting deploy %s (args=%r, data=%r)",
            name,
            kwargs,
            data,
        )

        try:
            yield
        finally:
            # Restore the previous values even if the deploy body raised, so a
            # caught exception does not leak the deploy name into later ops.
            self.in_deploy = old_in_deploy
            self.current_deploy_name = old_deploy_name
            self.current_deploy_kwargs = old_deploy_kwargs
            self.current_deploy_data = old_deploy_data

            logger.debug(
                "Reset deploy to %s (args=%r, data=%r)",
                old_deploy_name,
                old_deploy_kwargs,
                old_deploy_data,
            )

    @memoize
    def _get_temp_directory(self) -> str:
        temp_directory = self.state.config.TEMP_DIR

        if temp_directory is None:
            # Local import avoids a circular dependency with the server fact module.
            from pyinfra.facts.server import TmpDir

            # Temp files cross the privilege boundary (eg uploads are written by the SSH
            # user then copied w/sudo), so resolve as the connecting user, not the calling op.
            temp_directory = self.get_fact(
                TmpDir, _sudo=False, _su_user=None, _doas=False, _dzdo=False
            )

        if not temp_directory:
            temp_directory = self.state.config.DEFAULT_TEMP_DIR

        return temp_directory

    def get_temp_dir_config(self) -> str:
        # Deploy files mutate the per-deploy `ctx_config` copy, not
        # `state.config` (see pyinfra.context), so prefer an explicit
        # override there: `config.TEMP_DIR = ...` inside a deploy must
        # land the askpass script under the requested directory (issue
        # #1729). A `ctx_config` carrying no explicit TEMP_DIR (the copy
        # of a default config, or a context leaked from elsewhere) must
        # not shadow a TEMP_DIR set on `state.config` via an
        # inventory/config file, so fall through to it rather than
        # swapping the config wholesale.
        ctx = ctx_config.get() if ctx_config.isset() else None
        config = self.state.config
        return (
            (ctx.TEMP_DIR if ctx is not None else None)
            or config.TEMP_DIR
            or config.DEFAULT_TEMP_DIR
        )

    def get_temp_filename(
        self,
        hash_key: str | None = None,
        hash_filename: bool = True,
        *,
        temp_directory: str | None = None,
    ) -> str:
        """
        Generate a temporary filename for this deploy.
        """

        temp_directory = temp_directory or self._get_temp_directory()

        if not hash_key:
            hash_key = str(uuid4())

        if hash_filename:
            hash_key = sha1_hash(hash_key)

        return f"{temp_directory}/pyinfra-{hash_key}"

    # Host facts
    #

    T = TypeVar("T")

    @overload
    def get_fact(self, name_or_cls: type[FactBase[T]], *args: Any, **kwargs: Any) -> T: ...

    @overload
    def get_fact(self, name_or_cls: type[ShortFactBase[T]], *args: Any, **kwargs: Any) -> T: ...

    def get_fact(self, name_or_cls: Any, *args: Any, **kwargs: Any) -> Any:
        """
        Get a fact for this host. Facts are not cached, so the fact's command runs on
        the host each time this is called.
        """
        return get_fact(self.state, self, name_or_cls, args=args, kwargs=kwargs)

    # Connector proxy
    #

    def _check_state(self) -> None:
        if not self.state:
            raise TypeError("Cannot call this function with no state!")

    def connect(
        self,
        reason: str | bool | None = None,
        show_errors: bool = True,
        raise_exceptions: bool = False,
    ) -> None:
        """
        Connect to the host using it's configured connector.
        """

        self._check_state()
        if not self.connected:
            self.state.trigger_callbacks("host_before_connect", self)

            try:
                self.connector.connect()
            except ConnectError as e:
                if show_errors:
                    log_message = f"{self.print_prefix}{format_text(e.args[0], 'red')}"
                    logger.error(log_message)

                self.state.trigger_callbacks("host_connect_error", self, e)

                if raise_exceptions:
                    raise
            else:
                log_message = f"{self.print_prefix}{format_text('Connected', 'green')}"
                if reason:
                    log_message = f"{log_message}{f' ({reason})'}"

                logger.info(log_message)
                self.state.trigger_callbacks("host_connect", self)
                self.connected = True

    def disconnect(self) -> None:
        """
        Disconnect from the host using it's configured connector.
        """
        self._check_state()

        # TODO: consider whether this should be here!
        remove_any_sudo_askpass_file(self)

        # Disconnect is an optional function for connectors if needed
        disconnect_func = getattr(self.connector, "disconnect", None)
        if disconnect_func:
            disconnect_func()

        self.state.trigger_callbacks("host_disconnect", self)
        self.connected = False

    def run_shell_command(self, *args: Any, **kwargs: Any) -> tuple[bool, CommandOutput]:
        """
        Low level method to execute a shell command on the host via it's configured connector.
        """
        self._check_state()
        return self.connector.run_shell_command(*args, **kwargs)

    def put_file(self, *args: Any, **kwargs: Any) -> bool:
        """
        Low level method to upload a file to the host via it's configured connector.
        """
        self._check_state()
        return self.connector.put_file(*args, **kwargs)

    def get_file(self, *args: Any, **kwargs: Any) -> bool:
        """
        Low level method to download a file from the host via it's configured connector.
        """
        self._check_state()
        return self.connector.get_file(*args, **kwargs)

    # Rsync - optional connector specific ability

    def check_can_rsync(self) -> None:
        self._check_state()
        return self.connector.check_can_rsync()

    def rsync(self, *args: Any, **kwargs: Any) -> bool:
        self._check_state()
        return self.connector.rsync(*args, **kwargs)
