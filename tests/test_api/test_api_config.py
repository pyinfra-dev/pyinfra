from unittest import TestCase
from unittest.mock import patch

from pyinfra.api import Config
from pyinfra.api.exceptions import PyinfraError


class TestStateApi(TestCase):
    def test_jinja_settings_copy(self):
        original = Config(
            JINJA_ENV_KWARGS={"trim_blocks": True},
            JINJA_FILTERS={"shout": str.upper},
            JINJA_GLOBALS={"label": "hello"},
            JINJA_TESTS={"positive": lambda value: value > 0},
        )
        copied = original.copy()
        for name in ("JINJA_ENV_KWARGS", "JINJA_FILTERS", "JINJA_GLOBALS", "JINJA_TESTS"):
            assert getattr(copied, name) == getattr(original, name)
            assert getattr(copied, name) is not getattr(original, name)
            getattr(copied, name).clear()
            assert getattr(original, name)
            assert getattr(Config(), name) is None

    def test_jinja_empty_settings_copy(self):
        names = ("JINJA_ENV_KWARGS", "JINJA_FILTERS", "JINJA_GLOBALS", "JINJA_TESTS")
        original = Config(**dict.fromkeys(names, {}))
        copied = original.copy()
        for name in names:
            assert getattr(copied, name) == {}
            assert getattr(copied, name) is not getattr(original, name)

    def test_require_pyinfra_requirement_ok(self):
        with patch("pyinfra.api.config.__version__", "100"):
            Config(REQUIRE_PYINFRA_VERSION=">=100")

    def test_require_pyinfra_requirement_too_low(self):
        with self.assertRaises(PyinfraError) as context:
            with patch("pyinfra.api.config.__version__", "99"):
                Config(REQUIRE_PYINFRA_VERSION=">=100")

        assert context.exception.args[0] == (
            "pyinfra version requirement not met (requires >=100, running 99)"
        )
