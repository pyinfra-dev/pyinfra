from __future__ import annotations

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString
from pyinfra.api.command import make_formatted_string_command

from .util.packages import PackageInfo, build_package_map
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


_IGNORE_PKG_MARKER = "__pyinfra_pacman_ignore_pkg__"
_IGNORE_GROUP_MARKER = "__pyinfra_pacman_ignore_group__"
_GROUPS_MARKER = "__pyinfra_pacman_groups__"


class PacmanPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns installed pacman packages as a map of names to ``PackageInfo``.
    Packages listed in ``IgnorePkg`` or belonging to any group listed in
    ``IgnoreGroup`` are ``HELD``. All other packages are ``INSTALLED``.

    .. code:: python

        {
            "linux": PackageInfo(
                name="linux",
                installed_versions=("6.12-1",),
                status=PackageStatus.HELD,
            ),
        }
    """

    @override
    def command(self) -> str:
        return (
            "pacman -Q && "
            f"echo {_IGNORE_PKG_MARKER} && pacman-config IgnorePkg && "
            f"echo {_IGNORE_GROUP_MARKER} && pacman-config IgnoreGroup && "
            f"echo {_GROUPS_MARKER} && pacman -Qg"
        )

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "pacman"

    default = dict

    @override
    def process(self, output: list[str]) -> dict[str, PackageInfo]:
        sections: dict[str, list[str]] = {
            _IGNORE_PKG_MARKER: [],
            _IGNORE_GROUP_MARKER: [],
            _GROUPS_MARKER: [],
        }
        packages: list[str] = []
        current = packages
        for line in output:
            if line in sections:
                current = sections[line]
            else:
                current.append(line)

        held = set(" ".join(sections[_IGNORE_PKG_MARKER]).split())
        groups = PacmanInstalledGroups().process(sections[_GROUPS_MARKER])
        for group in " ".join(sections[_IGNORE_GROUP_MARKER]).split():
            held.update(groups.get(group, []))

        return build_package_map(parse_packages(PACMAN_REGEX, packages), held=held)
