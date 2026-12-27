from __future__ import annotations

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand

from .util.packaging import parse_packages

NPM_REGEX = (
    r"^(?:[^\w@]*\s)?"
    r"((?:@[a-zA-Z0-9._~-]+/)?[a-zA-Z0-9._~-]+)"
    r"@([a-zA-Z0-9][a-zA-Z0-9._+-]*)"
    r"(?:\s+->\s+\S+)?\s*$"
)


class NpmPackages(FactBase):
    """
    Returns a dict of installed npm packages globally or in a given directory:

    .. code:: python

        {
            "package_name": ["version"],
        }
    """

    default = dict

    @override
    def requires_command(self, directory=None) -> str:
        return "npm"

    @override
    def command(self, directory=None):
        if directory:
            # A fact command that fails fails the host. `npm list` exits non-zero
            # (ELSPROBLEMS) whenever package.json declares dependencies that are
            # not installed yet, so tolerate its exit code and parse the stdout tree.
            return StringCommand(
                "!",
                "test",
                "-d",
                QuoteString(directory),
                "||",
                "(cd",
                QuoteString(directory),
                "&&",
                "npm",
                "list",
                "--depth=0",
                "||",
                "true)",
            )
        return "npm list -g --depth=0"

    @override
    def process(self, output):
        return parse_packages(NPM_REGEX, output)
