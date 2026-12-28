from __future__ import annotations

import time
import traceback
from itertools import product
from typing import TYPE_CHECKING, cast

import gevent
from paramiko import SSHException

from pyinfra import logger
from pyinfra.api.output import format_text
from pyinfra.connectors.util import (
    CommandOutput,
    OutputLine,
    buffer_stdin_for_retry,
    check_stdin_is_rewindable,
    get_stdin_position_for_retry,
    get_stdout_position_for_retry,
    prepare_stdin_for_host,
    reset_stdout_for_retry,
    rewind_stdin_for_retry,
)
from pyinfra.context import ctx_host, ctx_state
from pyinfra.progress import progress_spinner

from .arguments import CONNECTOR_ARGUMENT_KEYS, ConnectorArguments
from .command import FunctionCommand, PyinfraCommand, StringCommand
from .exceptions import NestedOperationError, PyinfraError
from .util import (
    format_exception,
    log_error_or_warning,
    log_host_command_error,
    log_operation_start,
    print_host_combined_output,
)

if TYPE_CHECKING:
    from .inventory import Host
    from .state import State


# Run a single host operation
#


def run_host_op(state: State, host: Host, op_hash: str) -> bool:
    state.trigger_callbacks("operation_host_start", host, op_hash)

    if op_hash not in state.ops[host]:
        logger.info(f"{host.print_prefix}{format_text('Skipped', 'blue')}")
        state.trigger_callbacks("operation_host_skipped", host, op_hash)
        return True

    op_meta = state.get_op_meta(op_hash)
    logger.debug("Starting operation %r on %s", op_meta.names, host)

    if host.executing_op_hash is None:
        host.executing_op_hash = op_hash
    else:
        host.nested_executing_op_hash = op_hash

    try:
        return _run_host_op(state, host, op_hash)
    finally:
        if host.nested_executing_op_hash:
            host.nested_executing_op_hash = None
        else:
            host.executing_op_hash = None


def _run_host_op(state: State, host: Host, op_hash: str) -> bool:
    op_data = state.get_op_data_for_host(host, op_hash)
    global_arguments = op_data.global_arguments

    ignore_errors = global_arguments["_ignore_errors"]
    continue_on_error = global_arguments["_continue_on_error"]
    timeout = global_arguments.get("_timeout", 0)

    # Extract retry arguments
    retries = global_arguments.get("_retries", 0)
    retry_delay = global_arguments.get("_retry_delay", 5)
    retry_until = global_arguments.get("_retry_until", None)

    executor_kwarg_keys = CONNECTOR_ARGUMENT_KEYS
    # See: https://github.com/python/mypy/issues/10371
    base_connector_arguments: ConnectorArguments = cast(
        ConnectorArguments,
        {key: global_arguments[key] for key in executor_kwarg_keys if key in global_arguments},  # type: ignore[literal-required] # noqa
    )
    # A one-shot iterator is consumed by the first attempt, so an operation retry or a
    # sudo password retry would send an empty payload. Buffer it before any command runs.
    if "_stdin" in base_connector_arguments:
        base_connector_arguments["_stdin"] = buffer_stdin_for_retry(
            base_connector_arguments["_stdin"]
        )

    stdin = base_connector_arguments.get("_stdin")
    stdout = base_connector_arguments.get("_stdout")
    stdin_position = None
    stdout_position = None
    if retries:
        # Checked before any command runs: the first attempt would consume the stream.
        check_stdin_is_rewindable(stdin)
        stdin_position = get_stdin_position_for_retry(stdin)
        stdout_position = get_stdout_position_for_retry(stdout)

    retry_attempt = 0
    did_error = False
    executed_commands = 0
    commands: list[PyinfraCommand] = []
    all_output_lines: list[OutputLine] = []

    # Retry loop
    while retry_attempt <= retries:
        did_error = False
        executed_commands = 0
        commands = []
        all_output_lines = []

        if retry_attempt:
            # The previous attempt consumed the `_stdin` payload and filled the `_stdout`
            # sink: put both back, or the retry sends an empty stdin and appends its output
            # to the previous attempt's.
            rewind_stdin_for_retry(stdin, stdin_position)
            reset_stdout_for_retry(stdout, stdout_position)

        for command in op_data.command_generator():
            commands.append(command)
            status = False
            connector_arguments = base_connector_arguments.copy()
            connector_arguments.update(command.connector_arguments)
            if "_stdin" in command.connector_arguments:
                connector_arguments["_stdin"] = prepare_stdin_for_host(
                    state, connector_arguments["_stdin"]
                )

            if not isinstance(command, PyinfraCommand):
                raise TypeError(f"{command} is an invalid pyinfra command!")

            if isinstance(command, FunctionCommand):
                try:
                    with gevent.Timeout(timeout, exception=TimeoutError):
                        status = command.execute(state, host, connector_arguments)
                        if command.allow_no_change and status is False:
                            commands.pop()
                            continue

                except TimeoutError as e:
                    log_host_command_error(host, e, timeout=timeout)

                except NestedOperationError:
                    host.log_styled("Error in nested operation", fg="red", log_func=logger.error)
                except Exception as e:
                    # Custom functions could do anything, so expect anything!
                    logger.warning(traceback.format_exc())
                    host.log_styled(
                        f"Unexpected error in Python callback: {format_exception(e)}",
                        fg="red",
                        log_func=logger.warning,
                    )

            elif isinstance(command, StringCommand):
                output_lines = CommandOutput([])
                try:
                    status, output_lines = command.execute(
                        state,
                        host,
                        connector_arguments,
                    )
                except (TimeoutError, OSError, SSHException) as e:
                    log_host_command_error(host, e, timeout=timeout)
                all_output_lines.extend(output_lines)
                # If we failed and have not already printed the stderr, print it
                if status is False and not state.print_output:
                    print_host_combined_output(host, output_lines)

            else:
                try:
                    status = command.execute(state, host, connector_arguments)
                except (TimeoutError, OSError, SSHException) as e:
                    log_host_command_error(host, e, timeout=timeout)

            # Break the loop to trigger a failure
            if status is False:
                did_error = True
                if continue_on_error is True:
                    continue
                break

            executed_commands += 1

        # Check if we should retry
        should_retry = False
        if retry_attempt < retries:
            # Retry on error
            if did_error:
                should_retry = True
            # Retry on condition if no error
            elif retry_until and not did_error:
                try:
                    output_data = {
                        "stdout_lines": [
                            line.line for line in all_output_lines if line.buffer_name == "stdout"
                        ],
                        "stderr_lines": [
                            line.line for line in all_output_lines if line.buffer_name == "stderr"
                        ],
                        "commands": [str(command) for command in commands],
                        "executed_commands": executed_commands,
                        "host": host.name,
                        "operation": ", ".join(state.get_op_meta(op_hash).names) or "Operation",
                    }
                    should_retry = retry_until(output_data)
                except Exception as e:
                    host.log_styled(
                        f"Error in retry_until function: {format_exception(e)}",
                        fg="red",
                        log_func=logger.warning,
                    )

        if should_retry:
            retry_attempt += 1
            state.trigger_callbacks("operation_host_retry", host, op_hash, retry_attempt, retries)
            op_name = ", ".join(state.get_op_meta(op_hash).names) or "Operation"
            host.log_styled(
                f"Retrying {op_name} (attempt {retry_attempt}/{retries}) after {retry_delay}s...",
                fg="yellow",
                log_func=logger.info,
            )
            time.sleep(retry_delay)
            continue

        break

    # Handle results
    op_success = return_status = not did_error
    host_results = state.get_results_for_host(host)

    if did_error is False:
        host_results.ops += 1
        host_results.success_ops += 1

        _status_text = "Success" if executed_commands > 0 else "No changes"
        if retry_attempt > 0:
            _status_text = f"{_status_text} on retry {retry_attempt}"

        _log_status = format_text(_status_text, "green" if executed_commands > 0 else "cyan")
        logger.info(
            f"{host.print_prefix}{_log_status}",
            extra={
                "pyinfra_status_changed": executed_commands > 0,
                "pyinfra_status_text": _status_text,
                "pyinfra_host": host.name,
            },
        )

        state.trigger_callbacks("operation_host_success", host, op_hash, retry_attempt)
    else:
        if ignore_errors:
            host_results.ignored_error_ops += 1
        else:
            host_results.error_ops += 1

        if executed_commands:
            host_results.partial_ops += 1

        _command_description = f"executed {executed_commands} commands"
        if retry_attempt > 0:
            _command_description = (
                f"{_command_description} (failed after {retry_attempt}/{retries} retries)"
            )

        log_error_or_warning(host, ignore_errors, _command_description, continue_on_error)

        # Ignored, op "completes" w/ ignored error
        if ignore_errors:
            host_results.ops += 1
            return_status = True

        # Unignored error -> False
        state.trigger_callbacks("operation_host_error", host, op_hash, retry_attempt, retries)

    op_data.operation_meta.set_complete(
        op_success,
        commands,
        CommandOutput(all_output_lines),
        retry_attempts=retry_attempt,
        max_retries=retries,
    )

    return return_status


# Run all operations strategies
#


def _run_host_op_with_context(state: State, host: Host, op_hash: str):
    with ctx_host.use(host):
        return run_host_op(state, host, op_hash)


def _is_nested_op(state: State, host: Host, op_hash: str) -> bool:
    op_data = state.ops[host].get(op_hash)
    if op_data is not None:
        return op_data.parent_op_hash is not None
    return any(
        op_hash in host_ops and host_ops[op_hash].parent_op_hash is not None
        for host_ops in state.ops.values()
    )


def _run_host_ops(state: State, host: Host, progress=None, op_order=None):
    """
    Run all ops for a single server.
    """

    logger.debug("Running all ops on %s", host)

    host_op_order = (
        op_order
        if op_order is not None
        else [op_hash for op_hash in state.get_op_order() if op_hash in state.ops[host]]
    )

    for op_hash in host_op_order:
        # Nested operations join the operation order when they first execute, so a host whose
        # loop starts after that (serial or no-wait runs) sees them here, after its own parent
        # operation already ran them.
        if _is_nested_op(state, host, op_hash):
            if progress:
                progress((host, op_hash))
            continue

        op_meta = state.get_op_meta(op_hash)
        log_operation_start(op_meta)

        result = _run_host_op_with_context(state, host, op_hash)

        # Trigger CLI progress if provided
        if progress:
            progress((host, op_hash))

        if result is False:
            raise PyinfraError(
                f"Error in operation {', '.join(op_meta.names)} on {host}",
            )


def _run_serial_ops(state: State):
    """
    Run all ops for all servers, one server at a time.
    """

    op_order = state.get_op_order()
    for host in list(state.inventory.get_active_hosts()):
        own_ops = [op_hash for op_hash in op_order if op_hash in state.ops[host]]
        host_operations = product([host], own_ops)
        with progress_spinner(host_operations, prefix_message=f"Running ({host.name})") as progress:
            try:
                _run_host_ops(
                    state,
                    host,
                    progress=progress,
                    op_order=own_ops,
                )
            except PyinfraError:
                state.fail_hosts({host})


def _run_no_wait_ops(state: State):
    """
    Run all ops for all servers at once.
    """

    op_order = state.get_op_order()
    host_ops = {
        host: [op_hash for op_hash in op_order if op_hash in state.ops[host]]
        for host in state.inventory.get_active_hosts()
    }
    hosts_operations = [
        (host, op_hash) for host, own_ops in host_ops.items() for op_hash in own_ops
    ]
    with progress_spinner(hosts_operations, prefix_message="Running operations") as progress:
        # Spawn greenlet for each host to run *all* ops
        if state.pool is None:
            raise PyinfraError("No pool found on state.")
        greenlet_to_host = {
            state.pool.spawn(
                _run_host_ops,
                state,
                host,
                progress=progress,
                op_order=own_ops,
            ): host
            for host, own_ops in host_ops.items()
        }
        gevent.joinall(list(greenlet_to_host))

        # `_run_host_ops` raises as soon as one of a host's operations fails, and nothing else
        # reports it here: a greenlet that ended with a pyinfra error is a host that failed.
        # Any other exception is a bug, and is raised rather than reported as a host failure -
        # the same distinction `_run_serial_ops` makes.
        failed_hosts = set()

        for greenlet, host in greenlet_to_host.items():
            exception = greenlet.exception
            if exception is None:
                continue
            if not isinstance(exception, PyinfraError):
                raise exception
            failed_hosts.add(host)

        state.fail_hosts(failed_hosts)


def _run_single_op(state: State, op_hash: str):
    """
    Run a single operation for all servers. Can be configured to run in serial.
    """

    state.trigger_callbacks("operation_start", op_hash)

    op_meta = state.get_op_meta(op_hash)
    log_operation_start(op_meta)

    op_name = ", ".join(op_meta.names) if op_meta.names else "operation"

    if op_meta.global_arguments["_serial"]:
        with progress_spinner(
            state.inventory.get_active_hosts(), prefix_message=op_name
        ) as progress:
            # For each host, run the op
            for host in state.inventory.get_active_hosts():
                result = _run_host_op_with_context(state, host, op_hash)
                progress(host)

                # Fail each host straight away so the fail percent can stop the
                # operation before it runs on the remaining hosts.
                if not result:
                    state.fail_hosts({host})

    else:
        # Start with the whole inventory in one batch
        batches = [list(state.inventory.get_active_hosts())]

        # If parallel set break up the inventory into a series of batches
        parallel = op_meta.global_arguments["_parallel"]
        if parallel:
            hosts = list(state.inventory.get_active_hosts())
            batches = [hosts[i : i + parallel] for i in range(0, len(hosts), parallel)]

        for batch in batches:
            with progress_spinner(batch, prefix_message=op_name) as progress:
                # Spawn greenlet for each host
                if state.pool is None:
                    raise PyinfraError("No pool found on state.")
                greenlet_to_host = {
                    state.pool.spawn(_run_host_op_with_context, state, host, op_hash): host
                    for host in batch
                }

                # Trigger CLI progress as hosts complete if provided
                for greenlet in gevent.iwait(greenlet_to_host.keys()):
                    host = greenlet_to_host[greenlet]
                    progress(host)

                # Get all the results
                failed_hosts = {
                    host for greenlet, host in greenlet_to_host.items() if not greenlet.get()
                }

            # Fail each batch's hosts before starting the next batch, so the fail
            # percent can stop the operation part way through.
            state.fail_hosts(failed_hosts)

    state.trigger_callbacks("operation_end", op_hash)


def run_ops(state: State, serial: bool = False, no_wait: bool = False):
    """
    Runs all operations across all servers in a configurable manner.

    Args:
        state (``pyinfra.api.State`` obj): the deploy state to execute
        serial (boolean): whether to run operations host by host
        no_wait (boolean): whether to wait for all hosts between operations
    """

    # Flag state as deploy in process
    state.is_executing = True

    with ctx_state.use(state):
        # Run all ops, but server by server
        if serial:
            _run_serial_ops(state)
        # Run all the ops on each server in parallel (not waiting at each operation)
        elif no_wait:
            _run_no_wait_ops(state)
        # Default: run all ops in order, waiting at each for all servers to complete
        else:
            for op_hash in state.get_op_order():
                _run_single_op(state, op_hash)
