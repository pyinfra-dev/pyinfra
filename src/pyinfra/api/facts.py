"""
The pyinfra facts API. Facts enable pyinfra to collect remote server state which
is used to "diff" with the desired state, producing the final commands required
for a deploy.

Note that the facts API does *not* use the global currently in context host so
it's possible to call facts on hosts out of context (ie give me the IP of this
other host B while I operate on this host A).
"""

from __future__ import annotations

import inspect
import re
from inspect import getcallargs
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

import gevent
from paramiko import SSHException
from typing_extensions import override

from pyinfra import logger
from pyinfra.api.output import format_text
from pyinfra.api import QuoteString, StringCommand
from pyinfra.api.arguments import all_global_arguments, pop_global_arguments
from pyinfra.api.exceptions import FactPreconditionError, FactProcessError, MissingCommandError
from pyinfra.api.util import (
    get_kwargs_str,
    log_error_or_warning,
    log_host_command_error,
    print_host_combined_output,
)
from pyinfra.connectors.util import CommandOutput
from pyinfra.context import ctx_host, ctx_state
from pyinfra.progress import progress_spinner

from .arguments import CONNECTOR_ARGUMENT_KEYS, FACT_EXCLUDED_ARGUMENT_KEYS

if TYPE_CHECKING:
    from pyinfra.api import Host, State

# Sentinel output line emitted when skip_unless_command binary is absent on the remote host.
_MISSING_COMMAND_MARKER = "##PYINFRA_NOCMD##"
_SU_OUTPUT_MARKER = "##PYINFRA_SU_READY##"

SUDO_REGEX = r"^sudo: unknown user"
SU_REGEXES = (
    r"^su: user .+ does not exist",
    r"^su: unknown login",
)


T = TypeVar("T", covariant=True)


class FactBase(Generic[T]):
    name: str

    abstract: bool = True

    shell_executable: str | None = None

    def command(self, *args, **kwargs) -> str | StringCommand:
        """Return the shell command that collects this fact.

        Implementations declare the fact's own parameters, eg ``(self, path: str) -> str``.
        """
        raise NotImplementedError

    is_deprecated = False

    deprecated_for: str | None = None

    def requires_command(self, *args, **kwargs) -> str | None:
        """Return the binary name that must exist on the remote host for this fact to run.
        If the binary is absent the fact returns its ``default()`` value silently.
        """
        return None

    def check_preconditions(self, state: State, host: Host, *args, **kwargs) -> str | None:
        """Check that this fact's prerequisites are satisfied before running.

        Override this method to call ``host.get_fact(...)`` and return:

        - ``None`` (or no return) — all prerequisites satisfied, proceed normally
        - ``"reason message"`` — prerequisite not satisfied with explanation

        The framework handles raising ``FactPreconditionError`` and phase-awareness
        automatically; fact authors never need to import exception classes.

        A fact that takes parameters receives them here, named as its ``command`` declares
        them, so a precondition can depend on which project or pool is being asked about. A
        fact whose ``command`` takes none is called with none, which is what every existing
        implementation already expects.

        The trailing ``*args``/``**kwargs`` are what let an implementation declare only what it
        needs — ``(self, state, host)``, or ``(self, state, host, pool=None)`` for one that
        depends on its own parameters — the way ``requires_command``'s implementations do.
        """
        return None

    @override
    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        module_name = cls.__module__.replace("pyinfra.facts.", "")
        cls.name = f"{module_name}.{cls.__name__}"

        # Check that fact's `command` method does not inadvertently take a global
        # argument, most commonly `name`.
        if hasattr(cls, "command") and callable(cls.command):
            command_args = set(inspect.signature(cls.command).parameters.keys())
            global_args = set([name for name, _ in all_global_arguments()])
            command_global_args = command_args & global_args

            if len(command_global_args) > 0:
                names = ", ".join(command_global_args)
                raise TypeError(f"{cls.name}'s arguments {names} are reserved for global arguments")

    @staticmethod
    def default() -> T:
        """
        Set the default attribute to be a type (eg list/dict).
        """

        return cast(T, None)

    def process(self, output: list[str]) -> T:
        # NOTE: TypeVar does not support a default, so we have to cast this str -> T
        return cast(T, "\n".join(output))

    def process_pipeline(self, args, output):
        return {arg: self.process([output[i]]) for i, arg in enumerate(args)}


class ShortFactBase(Generic[T]):
    name: str
    fact: type[FactBase]
    is_deprecated = False
    deprecated_for: str | None = None

    @override
    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        module_name = cls.__module__.replace("pyinfra.facts.", "")
        cls.name = f"{module_name}.{cls.__name__}"

    def process_data(self, data):
        return data


_already_logged_as_deprecated: set[type[FactBase] | type[ShortFactBase]] = set()


def get_short_facts(state: State, host: Host, short_fact, **kwargs):
    fact_data = get_fact(state, host, short_fact.fact, **kwargs)
    return short_fact().process_data(fact_data)


def _make_command(command_attribute, host_args):
    if callable(command_attribute):
        host_args.pop("self", None)
        return command_attribute(**host_args)
    return command_attribute


def _handle_fact_kwargs(state: State, host: Host, cls, args, kwargs):
    args = args or []
    kwargs = kwargs or {}

    # Start with a (shallow) copy of current operation kwargs if any
    ctx_kwargs: dict[str, Any] = (
        cast(dict[str, Any], host.current_op_global_arguments) or {}
    ).copy()
    # Update with the input kwargs (overrides)
    ctx_kwargs.update(kwargs)

    # Pop executor kwargs, pass remaining
    global_kwargs, _ = pop_global_arguments(state, host, cast(dict[str, Any], ctx_kwargs))

    fact_kwargs = {key: value for key, value in kwargs.items() if key not in global_kwargs}

    if args or fact_kwargs:
        # Merges args & kwargs into a single kwargs dictionary
        fact_kwargs = getcallargs(cls().command, *args, **fact_kwargs)

    return fact_kwargs, global_kwargs


def get_facts(state, *args, **kwargs):
    def get_host_fact(host, *args, **kwargs):
        with ctx_host.use(host):
            return get_fact(state, host, *args, **kwargs)

    with ctx_state.use(state):
        greenlet_to_host = {
            state.pool.spawn(get_host_fact, host, *args, **kwargs): host
            for host in state.inventory.get_active_hosts()
        }

    results = {}

    fact_cls = args[0] if args else None
    fact_name = getattr(fact_cls, "name", None) or getattr(fact_cls, "__name__", "facts")

    with progress_spinner(
        greenlet_to_host.values(), prefix_message=f"Gathering {fact_name}"
    ) as progress:
        for greenlet in gevent.iwait(greenlet_to_host.keys()):
            host = greenlet_to_host[greenlet]
            results[host] = greenlet.get()
            progress(host)

    return results


def get_fact(
    state: State,
    host: Host,
    cls: type[FactBase],
    args: Any | None = None,
    kwargs: Any | None = None,
    ensure_hosts: Any | None = None,
    apply_failed_hosts: bool = True,
) -> Any:
    if cls.is_deprecated and cls not in _already_logged_as_deprecated:
        _already_logged_as_deprecated.add(cls)
        msg = f"The {cls.__name__} fact is deprecated"
        if cls.deprecated_for is not None:
            msg = f"{msg}, please use: {cls.deprecated_for}"
        logger.warning(msg)

    if issubclass(cls, ShortFactBase):
        return get_short_facts(
            state,
            host,
            cls,
            args=args,
            kwargs=kwargs,
            ensure_hosts=ensure_hosts,
            apply_failed_hosts=apply_failed_hosts,
        )

    try:
        return _get_fact(
            state,
            host,
            cls,
            args,
            kwargs,
            ensure_hosts,
            apply_failed_hosts,
        )
    except MissingCommandError as e:
        # During the prepare phase the binary might not yet be installed (a prior
        # operation will install it).  Silently return the default so change
        # detection can proceed normally.
        if not state.is_executing:
            logger.debug(
                "Fact %s skipped on %s during prepare: %s",
                cls.__name__,
                host.print_prefix,
                e,
            )
            return cls().default()
        # During the execute phase the binary should already be present. If it
        # isn't, the deploy is incorrectly ordered (missing an install step?).
        # TODO(v4): remove this compat shim and let the exception propagate.
        logger.warning(
            "Fact %s skipped on %s: command not found: %s (this will raise an exception in v4)",
            cls.__name__,
            host.print_prefix,
            e,
        )
        return cls().default()
    except FactPreconditionError as e:
        # Same phase-aware logic: a precondition not satisfied during prepare
        # is normal (e.g. kernel module not yet loaded); during execute it is an
        # ordering error in the deploy.
        if not state.is_executing:
            logger.debug(
                "Fact %s skipped on %s during prepare: %s",
                cls.__name__,
                host.print_prefix,
                e,
            )
            return cls().default()
        raise


def _get_fact(
    state: State,
    host: Host,
    cls: type[FactBase],
    args: list | None = None,
    kwargs: dict | None = None,
    ensure_hosts: Any | None = None,
    apply_failed_hosts: bool = True,
) -> Any:
    fact = cls()
    name = fact.name

    fact_kwargs, global_kwargs = _handle_fact_kwargs(state, host, cls, args, kwargs)

    kwargs_str = get_kwargs_str(fact_kwargs)
    logger.debug(
        "Getting fact: %s (%s) (ensure_hosts: %r)",
        name,
        kwargs_str,
        ensure_hosts,
    )

    if not host.connected:
        host.connect(
            reason=f"to load fact: {name} ({kwargs_str})",
            raise_exceptions=True,
        )

    # Facts can override the shell (winrm powershell vs cmd support)
    if fact.shell_executable:
        global_kwargs["_shell_executable"] = fact.shell_executable

    # Check preconditions before running this fact's command. The fact's own arguments go
    # with it, minus the `self` that `getcallargs` collected alongside them — `_make_command`
    # drops it the same way before calling `command`.
    precondition_kwargs = {key: value for key, value in fact_kwargs.items() if key != "self"}
    if reason := fact.check_preconditions(state, host, **precondition_kwargs):
        raise FactPreconditionError(cls, reason)

    command = _make_command(fact.command, fact_kwargs)
    requires_command = _make_command(fact.requires_command, fact_kwargs)
    if requires_command:
        command = StringCommand(
            # If binary exists → run the fact command; otherwise emit the sentinel so
            # pyinfra can distinguish "binary absent" from "no output".
            "if",
            "command",
            "-v",
            QuoteString(requires_command),
            ">/dev/null",
            "2>&1;",
            "then",
            "(",
            command,
            ");",
            "else",
            "echo",
            f"'{_MISSING_COMMAND_MARKER}';",
            "fi",
        )

    status = False
    output = CommandOutput([])

    executor_kwargs = {
        key: value
        for key, value in global_kwargs.items()
        if key in CONNECTOR_ARGUMENT_KEYS and key not in FACT_EXCLUDED_ARGUMENT_KEYS
    }

    if executor_kwargs.get("_su_user"):
        command = StringCommand("printf", QuoteString(_SU_OUTPUT_MARKER), "&&", command)

    try:
        status, output = host.run_shell_command(
            command,
            print_output=state.print_fact_output,
            print_input=state.print_fact_input,
            **executor_kwargs,
        )
    except (TimeoutError, OSError, SSHException) as e:
        log_host_command_error(
            host,
            e,
            timeout=global_kwargs.get("_timeout"),
        )

    stdout_lines, stderr_lines = output.stdout_lines, output.stderr_lines
    if executor_kwargs.get("_su_user"):
        for index, line in enumerate(stdout_lines):
            if _SU_OUTPUT_MARKER in line:
                stdout_lines = stdout_lines[index:].copy()
                stdout_lines[0] = line.split(_SU_OUTPUT_MARKER, 1)[1]
                break

    # Detect the "binary absent" sentinel from the if/then/else shell guard.
    if status and stdout_lines == [_MISSING_COMMAND_MARKER]:
        cmd_str = str(requires_command) if requires_command else ""
        logger.debug(
            "Skipping fact %s on %s: command not found: %s",
            name,
            host.print_prefix,
            cmd_str,
        )
        raise MissingCommandError(cmd_str)

    data = fact.default()

    if status:
        if stdout_lines:
            try:
                data = fact.process(stdout_lines)
            except FactProcessError as e:
                log_error_or_warning(
                    host,
                    global_kwargs["_ignore_errors"],
                    description=(f"could not process fact: {name} {get_kwargs_str(fact_kwargs)}"),
                    exception=e,
                )

                # Check we've not failed
                if apply_failed_hosts and not global_kwargs["_ignore_errors"]:
                    state.fail_hosts({host})

    elif stderr_lines:
        # If we have error output and that error is sudo or su stating the user
        # does not exist, do not fail but instead return the default fact value.
        # This allows for users that don't currently but may be created during
        # other operations.
        first_line = stderr_lines[0]
        if executor_kwargs.get("_sudo_user") and re.match(SUDO_REGEX, first_line):
            status = True
        if executor_kwargs.get("_su_user") and any(
            re.match(regex, first_line) for regex in SU_REGEXES
        ):
            status = True

    if status:
        log_message = "{}{}".format(
            host.print_prefix,
            f"Loaded fact {format_text(name, bold=True)}{f' ({get_kwargs_str(kwargs)})' if kwargs else ''}",
        )
        if state.print_fact_info:
            logger.info(log_message)
        else:
            logger.debug(log_message)
    else:
        if not state.print_fact_output:
            print_host_combined_output(host, output)

        log_error_or_warning(
            host,
            global_kwargs["_ignore_errors"],
            description=(f"could not load fact: {name} {get_kwargs_str(fact_kwargs)}"),
        )

    # Check we've not failed
    if apply_failed_hosts and not status and not global_kwargs["_ignore_errors"]:
        state.fail_hosts({host})

    return data
