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
from collections.abc import Callable, Sequence
from inspect import getcallargs
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

import gevent
from paramiko import SSHException
from typing_extensions import ParamSpec, override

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

from .arguments import CONNECTOR_ARGUMENT_KEYS, AllArguments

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


class FactCore(Generic[T]):
    """
    This is the base class for all facts, whatever the underlying technique is used to collect it.
    It defines the interface that every fact must implement, with basic default implementations
    where relevant.
    It should really be called FactBase, but this would cause backwards compatibility issues as this
    name was used for the ShellFact class in the past.
    """

    name: str

    abstract: bool = True

    @staticmethod
    def default() -> T:
        """
        Set the default attribute to be a type (eg list/dict).
        """
        return cast(T, None)

    @classmethod
    def get(
        cls,
        state: State,
        host: Host,
        args: Sequence | None = None,
        kwargs: dict | None = None,
        apply_failed_hosts: bool = True,
    ) -> T:
        raise NotImplementedError

    @override
    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        module_name = cls.__module__.replace("pyinfra.facts.", "")
        cls.name = f"{module_name}.{cls.__name__}"


P = ParamSpec("P")


class DefaultMarker:
    pass


_DEFAULT_MARKER = DefaultMarker()


def fact(
    default_value: T | DefaultMarker = _DEFAULT_MARKER,
) -> Callable[[Callable[P, T]], type[FactCore[T]]]:
    """
    Decorator that takes a simple module function and turn it into the internal
    fact representation that consists of an object implementing FactCore interface.
    """

    def decorator(fact_func: Callable[P, T]) -> type[FactCore[T]]:
        class DecoratedFact(FactCore[T]):
            abstract = False

            @override
            @staticmethod
            def default() -> T:
                if isinstance(default_value, DefaultMarker):
                    return FactCore[T].default()
                else:
                    return default_value

            @override
            @classmethod
            def get(
                cls,
                state: State,
                host: Host,
                args: Sequence | None = None,
                kwargs: dict | None = None,
                apply_failed_hosts: bool = True,
            ) -> T:
                sig = inspect.signature(fact_func)
                parameters = sig.parameters

                if args is None:
                    call_args = []
                else:
                    call_args = list(args)

                if kwargs is None:
                    call_kwargs = {}
                else:
                    call_kwargs = kwargs.copy()

                    if "state" in call_kwargs:
                        raise TypeError("state cannot be provided as a keyword argument")
                    if "host" in call_kwargs:
                        raise TypeError("host cannot be provided as a keyword argument")

                positional_parameters = [
                    name
                    for name, candidate in parameters.items()
                    if candidate.kind
                    in (
                        inspect.Parameter.POSITIONAL_ONLY,
                        inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    )
                ]

                to_insert: list[tuple[int, str, object]] = []
                for name, obj in [
                    ("state", state),
                    ("host", host),
                ]:
                    if name in parameters:
                        if name in positional_parameters:
                            position = positional_parameters.index(name)
                            to_insert.append((position, name, obj))
                        else:
                            call_kwargs[name] = obj

                no_skip = True
                for index, name, obj in sorted(to_insert):
                    if no_skip and index <= len(call_args):
                        call_args.insert(index, obj)
                    else:
                        no_skip = False
                        call_kwargs[name] = obj

                bound_arguments = sig.bind(*call_args, **call_kwargs)
                return fact_func(*bound_arguments.args, **bound_arguments.kwargs)

        module_name = fact_func.__module__.replace("pyinfra.facts.", "")
        DecoratedFact.name = f"{module_name}.{fact_func.__name__}"
        DecoratedFact.__name__ = fact_func.__name__
        DecoratedFact.__module__ = module_name
        DecoratedFact.__doc__ = fact_func.__doc__

        return DecoratedFact

    return decorator


class ShellFact(FactCore[T]):
    """
    Base class for all shell-commands-based facts.
    """

    shell_executable: str | None = None

    def command(self, *args, **kwargs) -> str | StringCommand:
        """Return the shell command that collects this fact.

        Implementations declare the fact's own parameters, eg ``(self, path: str) -> str``.
        """
        raise NotImplementedError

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

        # Check that fact's `command` method does not inadvertently take a global
        # argument, most commonly `name`.
        if hasattr(cls, "command") and callable(cls.command):
            command_args = set(inspect.signature(cls.command).parameters.keys())
            global_args = set([name for name, _ in all_global_arguments()])
            command_global_args = command_args & global_args

            if len(command_global_args) > 0:
                names = ", ".join(command_global_args)
                raise TypeError(f"{cls.name}'s arguments {names} are reserved for global arguments")

    def process(self, output: list[str]) -> T:
        # NOTE: TypeVar does not support a default, so we have to cast this str -> T
        return cast(T, "\n".join(output))

    def process_pipeline(self, args, output):
        return {arg: self.process([output[i]]) for i, arg in enumerate(args)}

    def execute(
        self,
        fact_kwargs: dict[Any, Any] | dict[str, Any],
        global_kwargs: AllArguments,
        host: Host,
        name: str,
        state: State,
    ) -> tuple[CommandOutput, bool]:
        command = _make_command(self.command, fact_kwargs)
        requires_command = _make_command(self.requires_command, fact_kwargs)
        if requires_command:
            command = StringCommand(
                # If binary exists → run the fact command; otherwise emit the sentinel so
                # pyinfra can distinguish "binary absent" from "no output".
                "if",
                "command",
                "-v",
                requires_command,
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
            key: value for key, value in global_kwargs.items() if key in CONNECTOR_ARGUMENT_KEYS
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

        if executor_kwargs.get("_su_user"):
            for index, line in enumerate(output.combined_lines):
                if _SU_OUTPUT_MARKER in line.line and line.buffer_name == "stdout":
                    before_lines = [
                        line
                        for line in output.combined_lines[:index]
                        if line.buffer_name != "stdout"
                    ]
                    line.line = line.line.split(_SU_OUTPUT_MARKER, 1)[1]
                    after_lines = output.combined_lines[index + 1 :].copy()

                    output.combined_lines = [
                        *before_lines,
                        line,
                        *after_lines,
                    ]
                    break

        # Detect the "binary absent" sentinel from the if/then/else shell guard.
        if status and output.stdout_lines == [_MISSING_COMMAND_MARKER]:
            cmd_str = str(requires_command) if requires_command else ""
            logger.debug(
                "Skipping fact %s on %s: command not found: %s",
                name,
                host.print_prefix,
                cmd_str,
            )
            raise MissingCommandError(cmd_str)

        if not status and output.stderr_lines:
            # If we have error output and that error is sudo or su stating the user
            # does not exist, do not fail but instead return the default fact value.
            # This allows for users that don't currently but may be created during
            # other operations.
            first_line = output.stderr_lines[0]
            if executor_kwargs.get("_sudo_user") and re.match(SUDO_REGEX, first_line):
                status = True
            if executor_kwargs.get("_su_user") and any(
                re.match(regex, first_line) for regex in SU_REGEXES
            ):
                status = True

        return output, status

    @override
    @classmethod
    def get(
        cls,
        state: State,
        host: Host,
        args: Sequence | None = None,
        kwargs: dict | None = None,
        apply_failed_hosts: bool = True,
    ) -> T:
        try:
            return cls._get_fact(
                state,
                host,
                args,
                kwargs,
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

    @classmethod
    def _get_fact(
        cls,
        state: State,
        host: Host,
        args: Sequence | None = None,
        kwargs: dict | None = None,
        apply_failed_hosts: bool = True,
    ) -> T:
        fact = cls()
        name = fact.name

        fact_kwargs, global_kwargs = _handle_fact_kwargs(state, host, cls, args, kwargs)

        kwargs_str = get_kwargs_str(fact_kwargs)
        logger.debug(
            "Getting fact: %s (%s)",
            name,
            kwargs_str,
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

        output, status = fact.execute(
            fact_kwargs,
            global_kwargs,
            host,
            name,
            state,
        )

        data = fact.default()

        if status:
            if output.stdout_lines:
                try:
                    data = fact.process(output.stdout_lines)
                except FactProcessError as e:
                    log_error_or_warning(
                        host,
                        global_kwargs["_ignore_errors"],
                        description=(
                            f"could not process fact: {name} {get_kwargs_str(fact_kwargs)}"
                        ),
                        exception=e,
                    )

                    # Check we've not failed
                    if apply_failed_hosts and not global_kwargs["_ignore_errors"]:
                        state.fail_hosts({host})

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


class ShortcutFact(FactCore[T]):
    """Base class for short(cut) facts.

    Short facts re-process the data returned by their fact.
    For example this can be used to return a specific value from a complex fact.
    """

    name: str
    fact: type[FactCore]

    @override
    @classmethod
    def get(
        cls,
        state: State,
        host: Host,
        args: Sequence | None = None,
        kwargs: dict | None = None,
        apply_failed_hosts: bool = True,
    ) -> T:
        fact_data = cls.fact.get(state, host, args, kwargs, apply_failed_hosts)
        return cls().process_data(fact_data)

    def process_data(self, data):
        return data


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
    def get_host_fact(host, fact_cls, *args, **kwargs):
        with ctx_host.use(host):
            return fact_cls.get(state, host, *args, **kwargs)

    with ctx_state.use(state):
        greenlet_to_host = {
            state.pool.spawn(get_host_fact, host, *args, **kwargs): host
            for host in state.inventory.get_active_hosts()
        }

    results = {}

    with progress_spinner(greenlet_to_host.values()) as progress:
        for greenlet in gevent.iwait(greenlet_to_host.keys()):
            host = greenlet_to_host[greenlet]
            results[host] = greenlet.get()
            progress(host)

    return results


# Backwards compatibility aliases
FactBase = ShellFact
ShortFactBase = ShortcutFact


def get_fact(
    state: State,
    host: Host,
    cls: type[FactCore],
    args: Any | None = None,
    kwargs: Any | None = None,
    apply_failed_hosts: bool = True,
) -> Any:
    return cls.get(state, host, args, kwargs, apply_failed_hosts)


def get_short_facts(state: State, host: Host, short_fact: type[ShortcutFact], **kwargs):
    return short_fact.get(state, host, **kwargs)
