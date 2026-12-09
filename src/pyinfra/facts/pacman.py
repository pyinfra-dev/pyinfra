from __future__ import annotations

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString
from pyinfra.api.command import make_formatted_string_command

from .util.packaging import parse_packages

# `pacman -Q` output is two whitespace-free tokens: "<name> <version>"
PACMAN_REGEX = r"^(\S+)\s(\S+)"


class PacmanUnpackGroup(FactBase):
    """
    Returns a list of actual packages belonging to the provided package name,
    expanding groups or virtual packages.

    .. code:: python

        [
            "package_name",
        ]
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "pacman"

    default = list

    @override
    def command(self, package):
        # Accept failure here (|| true) for invalid/unknown packages
        return make_formatted_string_command(
            'pacman -S --print-format "%n" {0} || true', QuoteString(package)
        )

    @override
    def process(self, output):
        return output


class PacmanPackages(FactBase):
    """
    Returns a dict of installed pacman packages:

    .. code:: python

        {
            "package_name": ["version"],
        }
    """

    @override
    def command(self) -> str:
        return "pacman -Q"

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "pacman"

    default = dict

    @override
    def process(self, output):
        return parse_packages(PACMAN_REGEX, output)


class PacmanUpgradeablePackages(FactBase):
    """
    Simulate 'pacman -Su' and returns a dict of packages and new versions it would install.

    .. code:: python

        {
            "package_name": ["new_version"],
        }
    """

    @override
    def command(self) -> str:
        # LC_ALL=C: Ensure the output is in english, as we want to parse it
        # echo '##PYINFRA_END##' ensures some output even if no packages are upgradeable.
        # This causes process() to run which turns the Fact into {} instead of default (None).
        # None means the fact failed to run. {} means the fact worked and there are no upgrades.
        return "LC_ALL=C pacman -Su --color never --print --print-format '%n %v' && echo '##PYINFRA_END##'"

    @override
    def requires_command(self) -> str:
        return "pacman"

    @override
    def process(self, output):
        if output[-1] != "##PYINFRA_END##":
            raise Exception("Did not get expected end marker")
        return parse_packages(PACMAN_REGEX, output[:-1])
