from datetime import datetime
from unittest import TestCase

from pyinfra.facts.util.win_files import _parse_time, parse_win_ls_output


class TestWinFilesTimeParsing(TestCase):
    def test_parse_time_12_hour_am_pm(self):
        assert _parse_time("01/15/2024 02:30 PM") == datetime(2024, 1, 15, 14, 30)
        assert _parse_time("01/15/2024 12:30 AM") == datetime(2024, 1, 15, 0, 30)
        assert _parse_time("01/15/2024 12:30 PM") == datetime(2024, 1, 15, 12, 30)
        assert _parse_time("01/15/2024 02:30 AM") == datetime(2024, 1, 15, 2, 30)

    def test_parse_win_ls_output_pm_mtime(self):
        result = parse_win_ls_output("-a---- 01/15/2024 02:30 PM 1234 report.txt", "file")
        assert result is not None
        assert result["mtime"] == datetime(2024, 1, 15, 14, 30)
        assert result["name"] == "report.txt"
        assert result["size"] == "1234"
        assert result["type"] == "file"

    def test_parse_time_invalid_returns_none(self):
        assert _parse_time("01/15/2024 13:30 PM") is None
