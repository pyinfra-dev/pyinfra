"""Coverage for the Rich spinner replacing the legacy stderr animation."""

from io import StringIO
from unittest.mock import patch

import pytest
from rich.console import Console
from rich.errors import LiveError

from pyinfra import progress


@pytest.fixture
def spinner(monkeypatch):
    monkeypatch.delenv("PYINFRA_PROGRESS", raising=False)
    monkeypatch.setattr(progress, "_progress", None)
    monkeypatch.setattr(progress, "_active_spinners", 0)
    with (
        patch.object(progress, "is_output_active", return_value=True),
        patch.object(progress, "Progress") as factory,
    ):
        yield factory


def test_spinner_is_transient_and_uses_shared_console(spinner):
    with progress.progress_spinner(["host-a", "host-b"]) as advance:
        advance("host-a")
        advance("host-b")

    assert spinner.call_args.kwargs["console"] is progress.get_console()
    assert spinner.call_args.kwargs["transient"] is True
    assert spinner.call_args.kwargs["auto_refresh"] is False
    bar = spinner.return_value
    bar.start.assert_called_once()
    assert bar.update.call_count == 2
    bar.remove_task.assert_called_once()
    bar.stop.assert_called_once()
    assert progress._progress is None
    assert progress._active_spinners == 0


def test_nested_spinners_share_one_display(spinner):
    with progress.progress_spinner(["outer"]):
        with progress.progress_spinner(["inner"]) as advance:
            advance("inner")
        spinner.return_value.stop.assert_not_called()
    spinner.assert_called_once()
    spinner.return_value.start.assert_called_once()
    spinner.return_value.stop.assert_called_once()


def test_spinner_cleans_up_after_exception(spinner):
    with pytest.raises(ValueError, match="Invalid complete item"):
        with progress.progress_spinner(["host-a"]) as advance:
            advance("unknown-host")
    spinner.return_value.stop.assert_called_once()
    assert progress._progress is None
    assert progress._active_spinners == 0


def test_spinner_does_not_replace_an_active_tree(spinner):
    spinner.return_value.start.side_effect = LiveError("already active")
    with progress.progress_spinner(["host-a"]) as advance:
        advance("host-a")
    spinner.return_value.add_task.assert_not_called()
    spinner.return_value.stop.assert_not_called()
    assert progress._progress is None
    assert progress._active_spinners == 0


@pytest.mark.parametrize("output_active", [False, True])
def test_progress_off_does_not_create_display(spinner, monkeypatch, output_active):
    monkeypatch.setenv("PYINFRA_PROGRESS", "off")
    with patch.object(progress, "is_output_active", return_value=output_active):
        with progress.progress_spinner(["host-a"]) as advance:
            advance("host-a")
    spinner.assert_not_called()


def test_api_without_cli_output_does_not_create_display(spinner):
    with patch.object(progress, "is_output_active", return_value=False):
        with progress.progress_spinner(["host-a"]) as advance:
            advance("host-a")
    spinner.assert_not_called()


@pytest.mark.parametrize("legacy_windows", [False, True])
@pytest.mark.parametrize("width", [20, 80])
def test_rich_handles_wide_labels_and_console_cleanup(monkeypatch, legacy_windows, width):
    monkeypatch.delenv("PYINFRA_PROGRESS", raising=False)
    monkeypatch.setattr(progress, "_progress", None)
    monkeypatch.setattr(progress, "_active_spinners", 0)
    console = Console(
        file=StringIO(), force_terminal=True, legacy_windows=legacy_windows, width=width
    )
    with (
        patch.object(progress, "is_output_active", return_value=True),
        patch.object(progress, "get_console", return_value=console),
    ):
        with progress.progress_spinner(["서버-a", "서버-b"], prefix_message="서버 작업") as advance:
            bar = progress._progress
            assert bar is not None
            assert bar.console is console
            advance("서버-a")
            advance("서버-b")
        assert not bar.live.is_started
        # A stopped transient display must release the console for later output.
        with progress.progress_spinner(["next-host"]) as advance:
            advance("next-host")
    assert progress._progress is None
    assert progress._active_spinners == 0
