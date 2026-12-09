"""
Manage pacman packages. (Arch Linux package manager)
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import operation
from pyinfra.facts.pacman import PacmanPackages, PacmanUnpackGroup, PacmanUpgradeablePackages

from .util.packaging import ensure_packages


@operation()
def upgrade():
    """
    Upgrades all pacman packages.
    """

    changes = host.get_fact(PacmanUpgradeablePackages)
    if changes is None:
        # Simulating pacman command failed, so the actual
        # operation will probably fail too:
        yield "pacman --noconfirm --noprogressbar --color never -Su"
    elif len(dict(changes)) == 0:
        host.noop("pacman -Su skipped, no changes would be performed")
        return
    else:
        yield "pacman --noconfirm --noprogressbar --color never -Su"


_upgrade = upgrade._inner  # noqa: E305


@operation(is_idempotent=False)
def update():
    """
    Updates pacman repositories.
    """

    yield "pacman --color never --noprogressbar -Sy"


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

    yield from ensure_packages(
        host,
        packages,
        host.get_fact(PacmanPackages),
        present,
        install_command="pacman --noconfirm -S",
        uninstall_command="pacman --noconfirm -R",
        expand_package_fact=lambda package: host.get_fact(PacmanUnpackGroup, package=package),
    )
