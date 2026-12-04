import os
from collections import deque
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from pyinfra import progress


class FrameStopEvent:
    """
    Stands in for the spinner's stop event so frames render deterministically: each
    wait queues up the next message, and the spinner stops after the last one.
    """

    def __init__(self, progress_queue, messages):
        self.progress_queue = progress_queue
        self.pending_messages = list(messages[1:])
        self.frame_count = len(messages)
        self.frames = 0

    def is_set(self):
        return self.frames >= self.frame_count

    def wait(self, timeout=None):
        self.frames += 1
        if self.pending_messages:
            self.progress_queue.append(self.pending_messages.pop(0))


def render_spinner(messages, is_windows):
    progress_queue = deque(messages[:1])
    stop_event = FrameStopEvent(progress_queue, messages)

    with (
        patch.object(progress, "IS_TTY", True),
        patch.object(progress, "IS_WINDOWS", is_windows),
        patch.object(progress.sys, "stderr", new_callable=StringIO) as stderr,
        # The CLI's JSON mode sets this in the process environment, silencing the spinner
        patch.dict(os.environ),
    ):
        os.environ.pop("PYINFRA_PROGRESS", None)
        progress._print_spinner(stop_event, progress_queue)

    return stderr.getvalue()


class TestPrintSpinner(TestCase):
    def test_line_cleared_before_next_write(self):
        output = render_spinner(["0% (0/2) - {host-a, host-b}", "50% (1/2)"], is_windows=False)

        first_frame, second_frame, rest = output.split("\r")
        assert first_frame.endswith(" 0% (0/2) - {host-a, host-b}")
        assert second_frame.startswith("\033[K")
        assert second_frame.endswith(" 50% (1/2)")
        assert rest == "\033[K"

    def test_windows_line_cleared_before_next_write(self):
        output = render_spinner(["0% (0/2) - {host-a, host-b}", "50% (1/2)"], is_windows=True)

        first_frame, second_frame, rest = output.split("\r")
        first_clear = " " * len(first_frame) + "\b" * len(first_frame)
        # Blanked with spaces then stepped back over, without a carriage return (which
        # would flush the line buffer) or an escape code (which older consoles print)
        assert second_frame.startswith(first_clear)
        second_text = second_frame.removeprefix(first_clear)
        assert second_text.endswith(" 50% (1/2)")
        assert rest == " " * len(second_text) + "\b" * len(second_text)
        assert "\033" not in output

    def test_windows_wide_characters_cleared_by_terminal_cells(self):
        output = render_spinner(["{서버-a, 서버-b}"], is_windows=True)

        frame, clear = output.split("\r")
        # Each of the four Hangul characters takes up two terminal cells
        width = len(frame) + 4
        assert clear == " " * width + "\b" * width
