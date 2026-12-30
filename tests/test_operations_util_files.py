import re
from unittest import TestCase

from pyinfra.operations.util.files import adjust_regex, strip_regex_anchors


class TestRegexAnchorHelpers(TestCase):
    def test_adjust_regex_escaped_trailing_dollar(self):
        pattern = adjust_regex("price=$", escape_regex_characters=True)
        self.assertEqual(pattern, r"^.*price=\$.*$")
        self.assertIsNotNone(re.fullmatch(pattern, "price=$10"))
        self.assertIsNotNone(re.fullmatch(pattern, "price=$"))

    def test_adjust_regex_preserves_unescaped_trailing_anchor(self):
        self.assertEqual(adjust_regex(r"foo$", escape_regex_characters=False), r"^.*foo$")
        self.assertEqual(adjust_regex(r"foo\\$", escape_regex_characters=False), r"^.*foo\\$")
        self.assertEqual(adjust_regex(r"foo\$", escape_regex_characters=False), r"^.*foo\$.*$")
        self.assertEqual(adjust_regex(r"foo\\\$", escape_regex_characters=False), r"^.*foo\\\$.*$")

    def test_strip_regex_anchors_backslash_parity(self):
        self.assertEqual(strip_regex_anchors("^foo$"), "foo")
        self.assertEqual(strip_regex_anchors(r"foo\$"), r"foo\$")
        self.assertEqual(strip_regex_anchors(r"foo\\$"), r"foo\\")
        self.assertEqual(strip_regex_anchors(r"foo\\\$"), r"foo\\\$")
