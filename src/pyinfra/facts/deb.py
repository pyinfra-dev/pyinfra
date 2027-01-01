from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString
from pyinfra.api.command import make_formatted_string_command

from .util.packages import PackageInfo, build_package_map

DEB_PACKAGE_NAME_REGEX = r"[a-zA-Z0-9\+\-\.]+"
DEB_PACKAGE_VERSION_REGEX = r"[a-zA-Z0-9:~\.\-\+]+"

_UPGRADEABLE_MARKER = "__pyinfra_deb_upgradeable__"


class DebArch(FactBase):
    """
    Returns the architecture string used in apt repository sources, eg ``amd64``.
    """

    @override
    def command(self) -> str:
        return "dpkg --print-architecture"

    @override
    def requires_command(self) -> str:
        return "dpkg"


class DebPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of installed dpkg packages to ``PackageInfo``. Held packages
    (``apt-mark hold``) are ``HELD``. Available upgrades come from ``apt list
    --upgradable``. On hosts without ``apt`` no package is ``UPGRADEABLE``.

    Names have no architecture suffix. A package installed for several
    architectures is ``HELD`` when any of them is held.

    .. code:: python

        {
            "curl": PackageInfo(
                name="curl",
                installed_versions=("7.88.1-10+deb12u8",),
                available_version="7.88.1-10+deb12u12",
                status=PackageStatus.UPGRADEABLE,
            ),
        }
    """

    @override
    def command(self) -> str:
        return (
            "dpkg -l && "
            f"echo {_UPGRADEABLE_MARKER} && "
            "if command -v apt >/dev/null 2>&1; then LC_ALL=C apt list --upgradable; fi"
        )

    @override
    def requires_command(self) -> str:
        return "dpkg"

    default = dict

    regex = (
        rf"^[i|h]i\s+({DEB_PACKAGE_NAME_REGEX}):?[a-zA-Z0-9]*\s+({DEB_PACKAGE_VERSION_REGEX}).+$"
    )
    upgradeable_regex = (
        rf"^({DEB_PACKAGE_NAME_REGEX})(?::[a-zA-Z0-9]+)?/\S+\s+({DEB_PACKAGE_VERSION_REGEX})"
        r"\s+\S+\s+\[upgradable from: "
    )

    @override
    def process(self, output: list[str]) -> dict[str, PackageInfo]:
        installed: dict[str, set[str]] = {}
        upgradeable: dict[str, str] = {}
        held: set[str] = set()
        in_upgradeable = False

        for line in output:
            if line.strip() == _UPGRADEABLE_MARKER:
                in_upgradeable = True
                continue

            if in_upgradeable:
                match = re.match(self.upgradeable_regex, line)
                if match:
                    upgradeable[match.group(1)] = match.group(2)
                continue

            match = re.match(self.regex, line)
            if match:
                name, version = match.groups()
                installed.setdefault(name, set()).add(version)
                if line.startswith("h"):
                    held.add(name)

        return build_package_map(installed, upgradeable, held)


class DebPackage(FactBase):
    """
    Returns information on a .deb archive or installed package.

    Package resolution depends on the remote current working directory and is
    therefore not idempotent:

    * Names that do not match the shell pattern ``*.deb`` query the installed
      package database.
    * Names that match ``*.deb`` inspect the archive only when that file exists
      in the current working directory. Otherwise they query the installed
      package database.

    Consequently, archive names such as ``package.deb.old`` and
    ``package.deb~`` cannot be queried as files. Older pyinfra versions tried
    to inspect any existing path as an archive instead.
    """

    _regexes = {
        "name": rf"^Package:\s+({DEB_PACKAGE_NAME_REGEX})$",
        "version": rf"^Version:\s+({DEB_PACKAGE_VERSION_REGEX})$",
    }

    @override
    def requires_command(self, package) -> str:
        return "dpkg"

    @override
    def command(self, package):
        return make_formatted_string_command(
            "test -f {0} && case {0} in *.deb) dpkg -I {0} ;; *) dpkg -s {0} 2>/dev/null || true ;; esac || dpkg -s {0} 2>/dev/null || true",
            QuoteString(package),
        )

    @override
    def process(self, output):
        data = {}

        for line in output:
            line = line.strip()
            status_match = re.match(r"^Status:\s+\S+\s+\S+\s+(\S+)$", line)
            if status_match:
                if status_match.group(1) != "installed":
                    return None
                continue
            for key, regex in self._regexes.items():
                matches = re.match(regex, line)
                if matches:
                    value = matches.group(1)
                    data[key] = value
                    break

        return data
