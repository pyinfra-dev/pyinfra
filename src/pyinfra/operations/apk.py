"""
Manage apk packages. (Alpine Linux)
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import operation
from pyinfra.facts.apk import ApkPackages

from .util.packaging import ensure_packages


@operation(is_idempotent=False)
def upgrade(available: bool = False, allow_untrusted: bool = False):
    """
    Upgrades all apk packages.

    + available: force all packages to be upgraded (recommended on whole Alpine version upgrades)
    + allow_untrusted: pass ``--allow-untrusted`` to apk, disabling package signature verification
    """

    command = "apk upgrade --available" if available else "apk upgrade"
    if allow_untrusted:
        command += " --allow-untrusted"
    yield command


_upgrade = upgrade._inner  # noqa: E305


@operation(is_idempotent=False)
def update(allow_untrusted: bool = False):
    """
    Updates apk repositories.

    + allow_untrusted: pass ``--allow-untrusted`` to apk, disabling package signature verification
    """

    yield "apk update --allow-untrusted" if allow_untrusted else "apk update"


_update = update._inner  # noqa: E305


@operation()
def packages(
    packages: str | list[str] | None = None,
    present=True,
    latest=False,
    update=False,
    upgrade=False,
    allow_untrusted: bool = False,
):
    """
    Add/remove/update apk packages.

    + packages: list of packages to ensure
    + present: whether the packages should be installed
    + latest: whether to upgrade packages without a specified version
    + update: run ``apk update`` before installing packages
    + upgrade: run ``apk upgrade`` before installing packages
    + allow_untrusted: pass ``--allow-untrusted`` to apk, disabling package signature verification

    Versions:
        Package versions can be pinned like apk: ``<pkg>=<version>``.

    **Examples:**

    .. code:: python

        from pyinfra.operations import apk
        # Update package list and install packages
        apk.packages(
            name="Install Asterisk and Vim",
            packages=["asterisk", "vim"],
            update=True,
        )

        # Install the latest versions of packages (always check)
        apk.packages(
            name="Install latest Vim",
            packages=["vim"],
            latest=True,
        )
    """

    if update:
        yield from _update(allow_untrusted=allow_untrusted)

    if upgrade:
        yield from _upgrade(allow_untrusted=allow_untrusted)

    yield from ensure_packages(
        host,
        packages,
        host.get_fact(ApkPackages),
        present,
        install_command="apk add --allow-untrusted" if allow_untrusted else "apk add",
        uninstall_command="apk del",
        upgrade_command="apk upgrade --allow-untrusted" if allow_untrusted else "apk upgrade",
        version_join="=",
        latest=latest,
    )
