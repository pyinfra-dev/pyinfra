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


class RecordingStderr(StringIO):
    """
    Records how much had been written at each flush, as the line clearing only works
    if it stays in the buffer until the next output.
    """

    def __init__(self):
        super().__init__()
        self.flushed_at = []

    def flush(self):
        self.flushed_at.append(len(self.getvalue()))
        super().flush()


def render_spinner(messages, is_windows, terminal_width=80):
    progress_queue = deque(messages[:1])
    stop_event = FrameStopEvent(progress_queue, messages)

    with (
        patch.object(progress, "IS_TTY", True),
        patch.object(progress, "IS_WINDOWS", is_windows),
        patch.object(progress, "TERMINAL_WIDTH", terminal_width),
        patch.object(progress.sys, "stderr", new_callable=RecordingStderr) as stderr,
        # The CLI's JSON mode sets this in the process environment, silencing the spinner
        patch.dict(os.environ),
    ):
        os.environ.pop("PYINFRA_PROGRESS", None)
        progress._print_spinner(stop_event, progress_queue)

    return stderr


def flushed_only_after_carriage_returns(stderr):
    output = stderr.getvalue()
    return stderr.flushed_at == [i + 1 for i, char in enumerate(output) if char == "\r"]


class TestPrintSpinner(TestCase):
    def test_line_cleared_before_next_write(self):
        stderr = render_spinner(["0% (0/2) - {host-a, host-b}", "50% (1/2)"], is_windows=False)

        first_frame, second_frame, rest = stderr.getvalue().split("\r")
        assert first_frame.endswith(" 0% (0/2) - {host-a, host-b}")
        assert second_frame.startswith("\033[K")
        assert second_frame.endswith(" 50% (1/2)")
        assert rest == "\033[K"
        assert flushed_only_after_carriage_returns(stderr)

    def test_windows_line_cleared_before_next_write(self):
        stderr = render_spinner(["0% (0/2) - {host-a, host-b}", "50% (1/2)"], is_windows=True)
        output = stderr.getvalue()

        first_frame, second_frame, rest = output.split("\r")
        first_clear = " " * len(first_frame) + "\b" * len(first_frame)
        # Blanked with spaces then stepped back over, without a carriage return (which
        # would flush the line buffer) or an escape code (which older consoles print)
        assert second_frame.startswith(first_clear)
        second_text = second_frame.removeprefix(first_clear)
        assert second_text.endswith(" 50% (1/2)")
        assert rest == " " * len(second_text) + "\b" * len(second_text)
        assert "\033" not in output
        assert flushed_only_after_carriage_returns(stderr)

    def test_windows_wide_characters_cleared_by_terminal_cells(self):
        stderr = render_spinner(["{서버-a, 서버-b}"], is_windows=True)

        frame, clear = stderr.getvalue().split("\r")
        # Each of the four Hangul characters takes up two terminal cells
        width = len(frame) + 4
        assert clear == " " * width + "\b" * width

    def test_windows_wrapped_line_cleared_within_row(self):
        # 30 cells wide, so it wraps in a 20 column terminal
        stderr = render_spinner(["{서버-a, 서버-b, 서버-c}"], is_windows=True, terminal_width=20)

        frame, clear = stderr.getvalue().split("\r")
        assert clear == " " * 19 + "\b" * 19
