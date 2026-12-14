from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase

from .util.packages import PackageInfo, build_package_map

# Source: https://superuser.com/a/1472405
# Modified to return version and release inside a single group and removed extra capturing groups
APK_REGEX = r"(.+)-([^-]+-r[^-]+) \S+ \{\S+\} \(.+?\)"
APK_UPGRADEABLE_REGEX = re.compile(r"^(.+)-(\d\S*)\s+<\s+(\S+)$")
APK_WORLD_PIN_REGEX = re.compile(r"^([^=~<>\s]+)[=~<>]")

_UPGRADEABLE_MARKER = "__pyinfra_apk_upgradeable__"
_WORLD_MARKER = "__pyinfra_apk_world__"


class ApkPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of installed apk packages to ``PackageInfo``. Available
    upgrades come from ``apk version``. Packages with version constraints in
    ``/etc/apk/world`` are ``HELD``.

    .. code:: python

        {
            "busybox": PackageInfo(
                name="busybox",
                installed_versions=("1.37.0-r19",),
                available_version="1.37.0-r21",
                status=PackageStatus.UPGRADEABLE,
            ),
        }
    """

    @override
    def command(self) -> str:
        return (
            "apk list --installed && "
            f"echo {_UPGRADEABLE_MARKER} && "
            "apk version -v -l '<' && "
            f"echo {_WORLD_MARKER} && "
            "if test -e /etc/apk/world; then cat /etc/apk/world; fi"
        )

    @override
    def requires_command(self) -> str:
        return "apk"

    default = dict

    @override
    def process(self, output: list[str]) -> dict[str, PackageInfo]:
        installed: dict[str, set[str]] = {}
        upgradeable: dict[str, str] = {}
        held: set[str] = set()
        section = "installed"

        for line in output:
            stripped_line = line.strip()
            if stripped_line == _UPGRADEABLE_MARKER:
                section = "upgradeable"
                continue
            if stripped_line == _WORLD_MARKER:
                section = "world"
                continue

            if section == "installed":
                match = re.match(APK_REGEX, line)
                if match:
                    installed.setdefault(match.group(1), set()).add(match.group(2))
            elif section == "upgradeable":
                match = APK_UPGRADEABLE_REGEX.match(stripped_line)
                if match:
                    upgradeable[match.group(1)] = match.group(3)
            elif stripped_line and not stripped_line.startswith(("#", "!")):
                match = APK_WORLD_PIN_REGEX.match(stripped_line)
                if match:
                    held.add(match.group(1).split("@", 1)[0])

        return build_package_map(installed, upgradeable, held)
