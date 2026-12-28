"""
Manage npm (aka node aka Node.js) packages.
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import QuoteString, StringCommand, operation
from pyinfra.facts.npm import NpmPackages

from .util.packaging import PkgInfo, ensure_packages


def _parse_package(package: str) -> PkgInfo:
    """
    Split a ``<name>[@<version>]`` package into its name and version.

    A leading ``@`` starts a scope (eg ``@types/node``), so only an ``@`` past the
    first character separates the two. ``latest`` is npm's default dist-tag, so it
    counts as no version - which keeps ``<pkg>@latest`` idempotent.
    """

    index = package.rfind("@", 1)
    if index == -1:
        return PkgInfo(package, "", "@", "")

    name, version = package[:index], package[index + 1 :]
    return PkgInfo(name, "" if version == "latest" else version, "@", "")


@operation()
def packages(
    packages: str | list[str] | None = None,
    present=True,
    latest=False,
    directory: str | None = None,
):
    """
    Install/remove/update npm packages.

    + packages: list of packages to ensure
    + present: whether the packages should be present
    + latest: whether to upgrade packages without a specified version
    + directory: directory to manage packages for, defaults to global

    Versions:
        Package versions can be pinned like npm: ``<pkg>@<version>``.
    """

    if packages is None:
        return
    if isinstance(packages, str):
        packages = [packages]

    current_packages = host.get_fact(NpmPackages, directory=directory)

    install_command = (
        "npm install -g"
        if directory is None
        else StringCommand("cd", QuoteString(directory), "&&", "npm", "install")
    )

    uninstall_command = (
        "npm uninstall -g"
        if directory is None
        else StringCommand("cd", QuoteString(directory), "&&", "npm", "uninstall")
    )

    upgrade_command = (
        "npm update -g"
        if directory is None
        else StringCommand("cd", QuoteString(directory), "&&", "npm", "update")
    )

    yield from ensure_packages(
        host,
        [_parse_package(package) for package in packages],
        current_packages,
        present,
        install_command=install_command,
        uninstall_command=uninstall_command,
        upgrade_command=upgrade_command,
        latest=latest,
    )
