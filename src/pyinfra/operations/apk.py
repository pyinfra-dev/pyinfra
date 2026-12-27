"""
Manage apk packages on Alpine Linux and OpenWrt 25.12 and later.
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import operation
from pyinfra.facts.apk import ApkPackages
from pyinfra.facts.util.packages import PackageInfo, PackageStatus

from .util.packaging import ensure_packages


def _get_apk_packages() -> dict[str, PackageInfo]:
    return {
        name: PackageInfo.from_dict(package) if isinstance(package, dict) else package
        for name, package in host.get_fact(ApkPackages).items()
    }


@operation()
def upgrade(available: bool = False, allow_untrusted: bool = False):
    """
    Upgrade all apk packages with an available upgrade.

    + available: force all packages to be upgraded (recommended on whole Alpine version upgrades)
    + allow_untrusted: pass ``--allow-untrusted`` to apk, disabling package signature verification

    With ``available=True``, always run apk to allow repository downgrades.
    """

    if not available and not any(
        package.status is PackageStatus.UPGRADEABLE for package in _get_apk_packages().values()
    ):
        host.noop("all packages are up to date")
        return

    command = "apk upgrade"
    if available:
        command += " --available"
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
    present: bool = True,
    latest: bool = False,
    update: bool = False,
    upgrade: bool = False,
    allow_untrusted: bool = False,
):
    """
    Add/remove/update apk packages.

    + packages: list of packages to ensure
    + present: whether the packages should be installed
    + latest: upgrade installed packages with an available upgrade
    + update: run ``apk update`` before installing packages
    + upgrade: run ``apk upgrade`` when upgrades are available before installing packages
    + allow_untrusted: pass ``--allow-untrusted`` to apk, disabling package signature verification

    With a versionless request, packages constrained in ``/etc/apk/world`` are
    kept at their installed version, including with ``latest=True``, unless apk
    can upgrade them within their constraint. Requesting
    a different explicit version replaces the pin. Explicit removal is also allowed.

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

        # Install the latest versions of packages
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
        _get_apk_packages(),
        present,
        install_command="apk add --allow-untrusted" if allow_untrusted else "apk add",
        uninstall_command="apk del",
        upgrade_command="apk upgrade --allow-untrusted" if allow_untrusted else "apk upgrade",
        version_join="=",
        latest=latest,
    )
