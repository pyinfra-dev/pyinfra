from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase

from .util.packages import PackageInfo, build_package_map

# APK versions begin with a digit and may omit the release suffix (e.g. swconfig-12).
APK_REGEX = re.compile(r"^(\S+)-(\d[^\s-]*(?:-r\d+)?)\s")
APK_UPGRADEABLE_REGEX = re.compile(r"^(.+)-(\d\S*)\s+<\s+(\S+)$")
# apk 2 may append a repository tag to the name, apk 3 pads the counter with spaces.
APK_SIMULATED_UPGRADE_REGEX = re.compile(
    r"^\(\s*\d+/\d+\) Upgrading ([^\s@]+)(?:@\S+)? \(\S+ -> (\S+)\)$"
)
APK_WORLD_PIN_REGEX = re.compile(r"^([^=~<>\s]+)[=~<>]")

_UPGRADEABLE_MARKER = "__pyinfra_apk_upgradeable__"
_SIMULATED_MARKER = "__pyinfra_apk_simulated__"
_WORLD_MARKER = "__pyinfra_apk_world__"


class ApkPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of installed apk packages to ``PackageInfo``. Available
    upgrades come from ``apk version`` and ``apk upgrade --simulate``. Packages
    with version constraints in ``/etc/apk/world`` are ``HELD``, unless apk can
    upgrade them within their constraint.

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
        # The simulation fails without a package index or with an unsolvable world.
        # Constrained packages then stay held, and the other sections remain valid.
        return (
            "apk list --installed && "
            f"echo {_UPGRADEABLE_MARKER} && "
            "apk version -v -l '<' && "
            f"echo {_SIMULATED_MARKER} && "
            "{ apk upgrade --simulate || true; } && "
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
        simulated: dict[str, str] = {}
        held: set[str] = set()
        section = "installed"

        for line in output:
            stripped_line = line.strip()
            if stripped_line == _UPGRADEABLE_MARKER:
                section = "upgradeable"
                continue
            if stripped_line == _SIMULATED_MARKER:
                section = "simulated"
                continue
            if stripped_line == _WORLD_MARKER:
                section = "world"
                continue

            if section == "installed":
                match = APK_REGEX.match(stripped_line)
                if match:
                    installed.setdefault(match.group(1), set()).add(match.group(2))
            elif section == "upgradeable":
                match = APK_UPGRADEABLE_REGEX.match(stripped_line)
                if match:
                    upgradeable[match.group(1)] = match.group(3)
            elif section == "simulated":
                match = APK_SIMULATED_UPGRADE_REGEX.match(stripped_line)
                if match:
                    simulated[match.group(1)] = match.group(2)
            elif stripped_line and not stripped_line.startswith(("#", "!")):
                match = APK_WORLD_PIN_REGEX.match(stripped_line)
                if match:
                    held.add(match.group(1).split("@", 1)[0])

        return build_package_map(installed, upgradeable | simulated, held - simulated.keys())
