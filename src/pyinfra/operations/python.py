"""
The Python module allows you to execute Python code within the context of a deploy.
"""

from __future__ import annotations

from collections.abc import Callable

from pyinfra.api import FunctionCommand, operation


@operation(
    is_idempotent=False,
    idempotent_notice=(
        "This operation will always execute the function and report a change "
        "unless the function returns ``False``."
    ),
    _set_in_op=False,
)
def call(function: Callable, *args, **kwargs):
    """
    Execute a Python function within a deploy.

    Returning ``False`` from the function marks the operation as having made no
    changes. Returning ``True``, ``None``, or any other value marks it as changed.
    Raising an exception marks the operation as failed.

    + function: the function to execute
    + args: arguments to pass to the function
    + kwargs: keyword arguments to pass to the function

    **Example:**

    .. code:: python

        from pyinfra.operations import python
        def my_callback(hello=None):
            command = 'echo hello'
            if hello:
                command = command + ' ' + hello

            status, stdout, stderr = host.run_shell_command(command=command, sudo=SUDO)
            assert status is True  # ensure the command executed OK

            if 'hello ' not in '\\n'.join(stdout):  # stdout/stderr is a *list* of lines
                raise Exception(
                    f'`{command}` problem with callback stdout:{stdout} stderr:{stderr}',
                )

        python.call(
            name="Run my_callback function",
            function=my_callback,
            hello="world",
        )

    """

    yield FunctionCommand(function, args, kwargs, allow_no_change=True)


@operation(is_idempotent=False, _set_in_op=False)
def raise_exception(exception: type[Exception], *args, **kwargs):
    """
    Raise a Python exception within a deploy.

    + exception: the exception class to raise
    + args: arguments passed to the exception creation
    + kwargs: keyword arguments passed to the exception creation

    **Example**:

    .. code:: python

        python.raise_exception(
            NotImplementedError,
            "This is not implemented",
            name="Raise NotImplementedError exception",
        )
    """

    def raise_exc(*args, **kwargs):  # pragma: no cover
        raise exception(*args, **kwargs)  # type: ignore[operator]

    yield FunctionCommand(raise_exc, args, kwargs)
