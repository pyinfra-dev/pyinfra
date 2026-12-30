from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase

from .util.packages import PackageInfo, build_package_map

# Separates installed-package lines from the `pkg version` remote comparison
# lines in the compound command output below.
_REMOTE_MARKER = "__pyinfra_pkg_remote__"

_REMOTE_HAS_RE = re.compile(r"\(remote has ([^)]+)\)")


class PkgPackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of installed pkg packages to ``PackageInfo``. On FreeBSD
    (``pkg``) entries carry the locked status (``HELD``, via ``pkg lock``) and
    available upgrades (``UPGRADEABLE``, compared against the remote
    catalogues). With the ``pkg_info`` fallback used on other BSDs every entry
    is ``INSTALLED``.

    .. code:: python

        {
            "zsh": PackageInfo(
                name="zsh",
                installed_versions=("5.9_5",),
                available_version="5.9_6",
                status=PackageStatus.UPGRADEABLE,
            ),
        }
    """

    # `pkg_info` line: the last hyphen before a digit starts the version, which an
    # OpenBSD flavor can follow, eg `vim-9.1.1265-gtk3`
    regex = r"^(\S+)-([0-9][^\s-]*)(?:-\S+)?\s"
    default = dict

    @override
    def command(self) -> str:
        return (
            "if command -v pkg >/dev/null 2>&1; then "
            f"pkg query '%n %v %k' && echo {_REMOTE_MARKER} && pkg version -vURL=; "
            "else pkg_info || true; fi"
        )

    @override
    def process(self, output: list[str]) -> dict[str, PackageInfo]:
        installed: dict[str, set[str]] = {}
        upgradeable: dict[str, str] = {}
        held: set[str] = set()

        # The marker only appears when `pkg query` ran, so its presence tells
        # us whether to parse `name version locked` fields or pkg_info lines.
        is_pkg_query = any(line.strip() == _REMOTE_MARKER for line in output)

        in_remote = False
        for line in output:
            if line.strip() == _REMOTE_MARKER:
                in_remote = True
                continue

            if in_remote:
                # `pkg version -vURL=` line: `name-version  <  needs updating (remote has X)`
                parts = line.split()
                if len(parts) >= 2 and parts[1] == "<":
                    match = _REMOTE_HAS_RE.search(line)
                    if match:
                        upgradeable[parts[0].rsplit("-", 1)[0]] = match.group(1)
                continue

            if is_pkg_query:
                # `pkg query '%n %v %k'` line: `name version locked(0|1)`
                parts = line.split()
                if len(parts) == 3 and parts[2] in ("0", "1"):
                    name, version, locked = parts
                    installed.setdefault(name, set()).add(version)
                    if locked == "1":
                        held.add(name)
            else:
                match = re.match(self.regex, line)
                if match:
                    installed.setdefault(match.group(1), set()).add(match.group(2))

        return build_package_map(installed, upgradeable, held)
