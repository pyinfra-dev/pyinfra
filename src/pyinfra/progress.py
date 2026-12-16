import asyncio
import math
import os
import platform
import sys
from collections import deque
from contextlib import contextmanager

from pyinfra.api.output import is_output_active

IS_WINDOWS = platform.system() == "Windows"

WAIT_TIME = 1 / 5
WAIT_CHARS = deque(("-", "/", "|", "\\"))

# Hacky way of getting terminal size (so can clear lines)
# Source: http://stackoverflow.com/questions/566746
IS_TTY = sys.stdout.isatty() and sys.stderr.isatty()
TERMINAL_WIDTH = 0

if IS_TTY:
    try:
        TERMINAL_WIDTH = os.get_terminal_size().columns
    except AttributeError:
        if not IS_WINDOWS:
            terminal_size = os.popen("stty size", "r").read().split()
            if len(terminal_size) == 2:
                TERMINAL_WIDTH = int(terminal_size[1])


def _should_print_spinner() -> bool:
    return IS_TTY and os.environ.get("PYINFRA_PROGRESS") != "off"


def _print_spinner_frame(progress_queue) -> None:
    # Imported here as nothing else in the core API imports Rich at import time
    from rich.cells import cell_len

    WAIT_CHARS.rotate(1)

    progress = progress_queue[-1] if progress_queue else ""

    text = f"    {' '.join((WAIT_CHARS[0], progress))}"

    sys.stderr.write(f"{text}\r")
    sys.stderr.flush()

    # In pyinfra_cli's __main__ we set stdout & stderr to be line buffered,
    # so write this escape code (clear line) into the buffer but don't flush,
    # such that any next print/log/etc clear the line first.
    if not IS_WINDOWS:
        sys.stderr.write("\033[K")
    else:
        # Older Windows consoles print escape codes literally, so blank the line with
        # spaces and step back over them instead (a "\r" would flush the buffer).
        # Counted in terminal cells, as wide (e.g. CJK) characters take up two.
        width = cell_len(text)
        if TERMINAL_WIDTH > 0:
            # Stay on the current row: if the line wrapped, the "\r" only went back
            # to the start of its last row, and spaces past it would spill onto the
            # next one.
            width = min(width, TERMINAL_WIDTH - 1)
        sys.stderr.write(" " * width + "\b" * width)


def _get_running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


@contextmanager
def progress_spinner(items, prefix_message=None):
    # If there's no current state context we're not in CLI mode, so just return a noop
    # handler and exit.
    if not is_output_active():
        yield lambda complete_item: None
        return

    if not isinstance(items, set):
        items = set(items)

    total_items = len(items)

    def make_progress_message(include_items=True):
        message_bits = []

        # If we only have 1 item, don't show %
        if total_items > 1:
            percentage_complete = 0
            complete = total_items - len(items)
            percentage_complete = int(math.floor(complete / total_items * 100))
            message_bits.append(
                f"{percentage_complete}% ({complete}/{total_items})",
            )

        if prefix_message:
            message_bits.append(prefix_message)

        if include_items and items:
            # Plus 3 for the " - " joining below
            message_length = sum((len(message) + 3) for message in message_bits)
            # -8 for padding left+right, -2 for {} wrapping
            items_allowed_width = TERMINAL_WIDTH - 10 - message_length

            if items_allowed_width > 0:
                items_string = f"{{{', '.join(f'{i}' for i in items)}}}"
                if len(items_string) >= items_allowed_width:
                    # -3 for the ...
                    items_string = f"{items_string[: items_allowed_width - 3]}...}}"

                message_bits.append(items_string)

        return " - ".join(message_bits)

    progress_queue = deque((make_progress_message(),))

    def progress(complete_item):
        if complete_item not in items:
            raise ValueError(
                f"Invalid complete item: {complete_item} not in {items}",
            )

        items.remove(complete_item)
        progress_queue.append(make_progress_message())

    # The spinner is a repeating event loop callback, so it keeps ticking while
    # host tasks and greenlets are waiting on I/O without needing its own task.
    loop = _get_running_loop()
    handle: asyncio.TimerHandle | None = None

    if loop is not None and _should_print_spinner():

        def tick() -> None:
            nonlocal handle
            _print_spinner_frame(progress_queue)
            handle = loop.call_later(WAIT_TIME, tick)

        tick()

    try:
        yield progress
    finally:
        if handle is not None:
            handle.cancel()
