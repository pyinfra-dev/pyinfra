"""
Manage pacman packages. (Arch Linux package manager)
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import operation
from pyinfra.facts.pacman import PacmanInstalledGroups, PacmanPackages, PacmanUnpackGroup
from pyinfra.facts.util.packages import PackageInfo, PackageStatus

from .util.packaging import ensure_packages


# helper function needed for the unit tests
def _get_pacman_packages() -> dict[str, PackageInfo]:
    return {
        name: PackageInfo.from_dict(package) if isinstance(package, dict) else package
        for name, package in host.get_fact(PacmanPackages).items()
    }


@operation()
def upgrade():
    """
    Upgrades all pacman packages.
    """

    current_packages = _get_pacman_packages()

    if not any(
        package.status is PackageStatus.UPGRADEABLE for package in current_packages.values()
    ):
        host.noop("all packages are up to date")
        return

    yield "pacman --noconfirm --noprogressbar -Su"


_upgrade = upgrade._inner  # noqa: E305


@operation(is_idempotent=False)
def update():
    """
    Updates pacman repositories.
    """

    yield "pacman --noprogressbar -Sy"


_update = update._inner  # noqa: E305


@operation()
def packages(
    packages: str | list[str] | None = None,
    present=True,
    update=False,
    upgrade=False,
):
    """
    Add/remove pacman packages.

    + packages: list of packages to ensure
    + present: whether the packages should be installed
    + update: run ``pacman -Sy`` before installing packages
    + upgrade: run ``pacman -Su`` before installing packages

    Removals match installed package names or local groups, not virtual package aliases.

    Versions:
        Package versions can be pinned like pacman: ``<pkg>=<version>``.

    **Example:**

    .. code:: python

        from pyinfra.operations import pacman
        pacman.packages(
            name="Install Vim and a plugin",
            packages=["vim-fugitive", "vim"],
            update=True,
        )
    """

    if update:
        yield from _update()

    if upgrade:
        yield from _upgrade()

    installed_packages = _get_pacman_packages()

    def expand_package(package: str) -> list[str | list[str]]:
        if present:
            return host.get_fact(PacmanUnpackGroup, package=package)
        if package in installed_packages:
            return []
        return host.get_fact(PacmanInstalledGroups).get(package, [])

    yield from ensure_packages(
        host,
        packages,
        installed_packages,
        present,
        install_command="pacman --noconfirm --noprogressbar -S",
        uninstall_command="pacman --noconfirm --noprogressbar -R",
        expand_package_fact=expand_package,
    )
