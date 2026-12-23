"""
Manage dnf packages and repositories. Note that dnf package names are case-sensitive.
"""

from __future__ import annotations

from pyinfra import host, state
from pyinfra.api import OperationValueError, QuoteString, StringCommand, operation
from pyinfra.facts.dnf import DnfDisabledModules, DnfEnabledModules
from pyinfra.facts.rpm import RpmPackageProvides, RpmPackages

from .util.packaging import ensure_packages, ensure_rpm, ensure_yum_repo


@operation(is_idempotent=False)
def key(src: str):
    """
    Add dnf gpg keys with ``rpm``.

    + src: filename or URL

    Note:
        always returns one command, not idempotent

    **Example:**

    .. code:: python

        from pyinfra import host
        from pyinfra.operations import dnf
        from pyinfra.facts.server import LinuxDistribution
        linux_id = host.get_fact(LinuxDistribution)["release_meta"].get("ID")
        dnf.key(
            name="Add the Docker gpg key",
            src=f"https://download.docker.com/linux/{linux_id}/gpg",
        )

    """

    yield StringCommand("rpm --import", QuoteString(src))


@operation()
def repo(
    src: str,
    present=True,
    baseurl: str | None = None,
    description: str | None = None,
    enabled=True,
    gpgcheck=True,
    gpgkey: str | None = None,
):
    # NOTE: if updating this docstring also update `yum.repo`
    """
    Add/remove/update dnf repositories.

    + src: URL or name for the ``.repo``   file
    + present: whether the ``.repo`` file should be present
    + baseurl: the baseurl of the repo (if ``name`` is not a URL)
    + description: optional verbose description
    + enabled: whether this repo is enabled
    + gpgcheck: whether set ``gpgcheck=1``
    + gpgkey: the URL to the gpg key for this repo

    ``Baseurl``/``description``/``gpgcheck``/``gpgkey``:
        These are only valid when ``name`` is a filename (ie not a URL). This is
        for manual construction of repository files. Use a URL to download and
        install remote repository files.

    **Examples:**

    .. code:: python

        # Download a repository file
        dnf.rpm(
            name="Install Docker-CE repo via URL",
            src="https://download.docker.com/linux/centos/docker-ce.repo",
        )

        # Create the repository file from baseurl/etc
        dnf.repo(
            name="Add the Docker CentOS repo",
            src="DockerCE",
            baseurl="https://download.docker.com/linux/centos/7/$basearch/stable",
        )
    """

    yield from ensure_yum_repo(
        host,
        src,
        baseurl,
        present,
        description,
        enabled,
        gpgcheck,
        gpgkey,
    )


@operation()
def rpm(src: str, present=True):
    # NOTE: if updating this docstring also update `yum.rpm`
    """
    Add/remove ``.rpm`` file packages.

    + src: filename or URL of the ``.rpm`` package
    + present: whether or not the package should exist on the system

    URL sources with ``present=False``:
        If the ``.rpm`` file isn't downloaded, pyinfra can't remove any existing
        package as the file won't exist until mid-deploy.

    **Example:**

    .. code:: python

        major_centos_version = host.get_fact(LinuxDistribution)["major"]
        dnf.rpm(
           name="Install EPEL rpm to enable EPEL repo",
           src=f"https://dl.fedoraproject.org/pub/epel/epel-release-latest-{major_centos_version}.noarch.rpm",
        )
    """

    yield from ensure_rpm(state, host, src, present, "dnf")


@operation(is_idempotent=False)
def update():
    """
    Updates all dnf packages.
    """

    yield "dnf update -y"


_update = update._inner  # noqa: E305 (for use below where update is a kwarg)


@operation()
def packages(
    packages: str | list[str] | None = None,
    present=True,
    latest=False,
    update=False,
    clean=False,
    nobest=False,
    extra_install_args: str | None = None,
    extra_uninstall_args: str | None = None,
):
    """
    Install/remove/update dnf packages & updates.

    + packages: packages to ensure
    + present: whether the packages should be installed
    + latest: whether to upgrade packages without a specified version
    + update: run ``dnf update`` before installing packages
    + clean: run ``dnf clean`` before installing packages
    + nobest: add the no best option to install and update
    + extra_install_args: additional arguments to the dnf install and update commands
    + extra_uninstall_args: additional arguments to the dnf uninstall command

    Versions:
        Package versions can be pinned as follows: ``<pkg>=<version>``

    **Examples:**

    .. code:: python

        # Update package list and install packages
        dnf.packages(
            name='Install Vim and Vim enhanced',
            packages=["vim-enhanced", "vim"],
            update=True,
        )

        # Install the latest versions of packages (always check)
        dnf.packages(
            name="Install latest Vim",
            packages=["vim"],
            latest=True,
        )
    """

    if clean:
        yield "dnf clean all"

    if update:
        yield from _update()

    install_options: list[str] = []

    if nobest:
        install_options.append("--nobest")

    if extra_install_args:
        install_options.append(extra_install_args)

    install_command = ["dnf", "install", "-y", *install_options]
    upgrade_command = ["dnf", "update", "-y", *install_options]

    uninstall_command = ["dnf", "remove", "-y"]

    if extra_uninstall_args:
        uninstall_command.append(extra_uninstall_args)

    yield from ensure_packages(
        host,
        packages,
        host.get_fact(RpmPackages),
        present,
        install_command=" ".join(install_command),
        uninstall_command=" ".join(uninstall_command),
        upgrade_command=" ".join(upgrade_command),
        version_join="=",
        latest=latest,
        # dnf5 remove does nothing for a name that is only provided, so
        # removals match the installed package name alone
        expand_package_fact=(
            (lambda package: host.get_fact(RpmPackageProvides, package=package))
            if present
            else None
        ),
        expand_match_any=True,
    )


@operation()
def module(
    module: str,
    stream: str | None = None,
    enabled: bool = True,
    switch: bool = False,
):
    """
    Manage a dnf module (application stream).

    + module: name of the dnf module
    + stream: name of the stream, required when ``enabled=True``, ignored \
              when ``enabled=False``
    + enabled: ``True`` (default) to enable the stream, ``False`` to disable the module
    + switch: switch to ``stream`` when another stream of the module is enabled, \
              ignored when ``enabled=False``

    Application streams let you install multiple parallel versions of the same
    component. Only one stream of a module can be enabled at a time.

    Stream switching:
        ``dnf module enable`` will refuse to switch streams when packages from
        the currently-active stream are installed. Pass ``switch=True`` to run
        ``dnf module switch-to`` instead, which enables the new stream and moves
        the installed packages over to it. This replaces installed packages with
        the versions from the new stream, so it is off by default.

        ``dnf module switch-to`` is not available in dnf5.

    **Examples:**

    .. code:: python

        from pyinfra.operations import dnf

        # Enable a stream
        dnf.module(
            name="Enable PostgreSQL 16 module stream",
            module="postgresql",
            stream="16",
            _sudo=True,
        )

        # Switch an already enabled module to another stream
        dnf.module(
            name="Switch the PHP module to the remi-8.4 stream",
            module="php",
            stream="remi-8.4",
            switch=True,
            _sudo=True,
        )

        # Disable a module (all streams become inactive)
        dnf.module(
            name="Disable the ruby module",
            module="ruby",
            enabled=False,
            _sudo=True,
        )
    """

    if enabled:
        if stream is None:
            raise OperationValueError("stream is required when enabled=True")
        enabled_modules = host.get_fact(DnfEnabledModules)
        if enabled_modules.get(module) == stream:
            host.noop(f"dnf module {module}:{stream} is already enabled")
            return
        action = "switch-to" if switch and module in enabled_modules else "enable"
        yield StringCommand(
            f"dnf module {action} -y",
            QuoteString(f"{module}:{stream}"),
        )
        return

    disabled = host.get_fact(DnfDisabledModules)
    if module in disabled:
        host.noop(f"dnf module {module} is already disabled")
        return
    yield StringCommand("dnf module disable -y", QuoteString(module))
