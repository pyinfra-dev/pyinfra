from __future__ import annotations

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, FactProcessError
from pyinfra.api.command import make_formatted_string_command
from .util.packages import PackageInfo, build_package_map

from .util.packaging import parse_packages

# `pacman -Q` output is two whitespace-free tokens: "<name> <version>"
PACMAN_REGEX = r"^(\S+)\s(\S+)"

_SEPARATOR = "__pyinfra_separator__"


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


class PacmanInstalledGroups(FactBase):
    """
    Returns installed pacman group members, keyed by group name.

    .. code:: python

        {"group_name": ["package_name"]}
    """

    default = dict

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "pacman"

    @override
    def command(self) -> str:
        return "pacman -Qg"

    @override
    def process(self, output: list[str]) -> dict[str, list[str]]:
        groups: dict[str, list[str]] = {}
        for line in output:
            fields = line.split()
            if len(fields) == 2:
                group, package = fields
                groups.setdefault(group, []).append(package)
        return groups


class PacmanPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of installed pacman packages and if upgrades are available.

    Some edge-cases like new dependencies and replacement packages are not represented.

    .. code:: python

        {
            "package_name": PackageInfo(
                name="package_name",
                installed_versions=("1.0.0",),
                available_version="1.1.0",
                status=PackageStatus.UPGRADEABLE,
            ),
        }
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "pacman"

    @override
    def command(self) -> str:
        # Failure of pacman -Su fails the entire Fact even when pacman -Q worked.
        # Rationale: Allowing the failure would lead pacman.upgrade to noop despite updates available
        return (
            "LC_ALL=C pacman -Q --color never && "
            f"echo {_SEPARATOR} && "
            "LC_ALL=C pacman -Su --noconfirm --color never --print --print-format '%n %v'"
        )

    default = dict

    @override
    def process(self, output):
        output = list(map(str.strip, output))
        try:
            separator_index = output.index(_SEPARATOR)
        except ValueError as e:
            raise FactProcessError(f"Could not find separator in output: {output}") from e
        existing_packages = parse_packages(PACMAN_REGEX, output[:separator_index])
        if len(existing_packages) == 0:
            raise FactProcessError(f"No packages found in output: {output}")
        upgradable_packages_sets = parse_packages(PACMAN_REGEX, output[separator_index + 1 :])
        upgradable_packages = {k: next(iter(v)) for k, v in upgradable_packages_sets.items()}

        return build_package_map(existing_packages, upgradable_packages, None)
