"""
Operations for ``uv``:
    + install, remove or upgrade Python packages
    + install, remove or upgrade  'tools'
    + create or remove virtual environments (venv's)
    + install the dependencies a project has locked
    + ensure the uv tool executable directory is on the PATH
"""

from __future__ import annotations

import shlex
from typing import Literal

from pyinfra import host, logger
from pyinfra.api.command import QuoteString, StringCommand
from pyinfra.api.exceptions import OperationError
from pyinfra.api.operation import operation
from pyinfra.facts import server
from pyinfra.facts.files import File
from pyinfra.facts.pip import PythonVersion
from pyinfra.facts.uv import (
    MANAGED_PYTHON,
    UV_CMD,
    UV_SUPPORTED_SHELLS,
    UvInstalledPythonsByVersion,
    UvPipPackages,
    UvProjectInSync,
    UvPythonVersion,
    UvShell,
    UvToolBinDir,
    UvToolShellConfigured,
    UvTools,
)
from pyinfra.operations import files
from pyinfra.operations.util.packaging import PkgInfo, ensure_packages
from pyinfra.operations.util.venv import check_existing_venv

# see  (see https://docs.astral.sh/uv/) for full details on uv


def addable_extras(extra_args: str | list[str] | None) -> str:
    return f" {' '.join(shlex.quote(e) for e in (extra_args or [])) if not isinstance(extra_args, str) else extra_args}"


def _flag_per_name(flag: str, argument: str, names: str | list[str] | None) -> list[str]:
    if names is None:
        return []
    if isinstance(names, str):
        names = [names]
    if not all(names):
        raise OperationError(f"`{argument}` names cannot be empty")
    return [arg for name in names for arg in (flag, name)]


@operation()
def packages(
    packages: str | list[str],
    *,
    requirements: str | None = None,
    present: bool = True,
    latest: bool = False,
    extra_args: str | list[str] | None = None,
):
    """
    Install/remove/update Python packages using ``uv pip``

    + packages: a package or list of packages to install/uninstall
    + requirements: optionally a path to a requirements file to install/uninstall. Default None.
    + present: whether the packages should be installed or uninstalled. Default True.
    + latest: whether to upgrade packages for which a version was not specified. Default False.
    + extra_args: zero or more additional arguments to the ``uv`` command. Default None.

    Python Package versions:
        Package versions can be specified in the `usual manner`_, e.g. ``<pkg>==<version>``.

    .. _usual manner: https://pip.pypa.io/en/stable/reference/requirement-specifiers/

    **Example:**

    .. code:: python

        uv.packages(
            name="Install Requests",
            packages=["requests"],
        )
    """
    extras = addable_extras(extra_args)
    install_command = f"{UV_CMD} pip install --no-progress{extras}"
    uninstall_command = f"{UV_CMD} pip uninstall --no-progress{extras}"
    upgrade_command = f"{UV_CMD} pip install --upgrade --no-progress{extras}"

    # (un)Install requirements
    if requirements:
        if present:
            yield f"{upgrade_command if latest else install_command} -r {requirements}"
        else:
            yield f"{uninstall_command} -r {requirements}"

    if packages:
        if isinstance(packages, str):
            packages = [packages]
        # PEP-0426 states that Python packages should be compared using lowercase, so lowercase the
        # current packages. PkgInfo.from_pep508 takes care of the package name
        current_packages = {
            pkg.lower(): version for pkg, version in host.get_fact(UvPipPackages).items()
        }

        yield from ensure_packages(
            host,
            list(filter(None, (PkgInfo.from_pep508(package) for package in packages))),
            current_packages,
            present,
            install_command=install_command,
            uninstall_command=uninstall_command,
            upgrade_command=upgrade_command,
            latest=latest,
        )

    if (not requirements) and (not packages):
        host.noop("neither packages nor requirements requested to be (un)installed")


@operation()
def pythons(
    versions: str | list[str],
    *,
    present: bool = True,
    managed: bool = True,
    extra_args: str | list[str] | None = None,
):
    """
    Install/remove Python version(s).

    + versions: a version or list of Python versions
    + present: whether the versions should be installed or removed. Default True.
    + managed: whether only managed or all available version should be considered. Default True.
    + extra_args: zero or more additional arguments to be passed to ``uv``. Default None.

    **Example:**

    .. code:: python

        uv.pythons(
            name="Install Python 3.13 and 3.14",
            versions=["3.14", "3.13"],
            present=True
        )
    """
    extras = addable_extras(extra_args)
    mgd_str = MANAGED_PYTHON if managed else ""
    install_command = f"{UV_CMD} python install --no-progress {mgd_str}{extras}"
    uninstall_command = f"{UV_CMD} python uninstall --no-progress {mgd_str}{extras}"
    current_versions = host.get_fact(UvInstalledPythonsByVersion, managed)

    if versions:
        # uv supports only one Python version at a time
        for version in [versions] if isinstance(versions, str) else versions:
            yield from ensure_packages(
                host,
                [version],
                current_versions,
                present,
                install_command=install_command,
                uninstall_command=uninstall_command,
            )
    else:
        host.noop("no Python versions requested to be (un)installed")


@operation()
def tools(
    tools: str | list[str],
    *,
    present: bool = True,
    latest: bool = False,
    extra_args: str | list[str] | None = None,
):
    """
    Install/remove/update packages using ``uv tool``.

    + tools: a package or list of packages to install as tools
    + present: whether the packages should be installed or uninstalled.  Default True.
    + latest: whether or not to upgrade packages without a specified version. Default False.
    + extra_args: zero or more additional arguments to ``uv``. Default None.

    Versions:
        Tool versions may be, but are not required to be, specified in the
        `usual manner`_: ``<pkg>==<version>``.

    **Example:**

    .. code:: python

        uv.tools(
            name="Install Pyinfra",
            tools=["pyinfra"],
            present=True
        )
    """
    extras = addable_extras(extra_args)
    install_command = f"{UV_CMD} tool install --no-progress{extras}"
    uninstall_command = f"{UV_CMD} tool uninstall --no-progress{extras}"
    upgrade_command = f"{UV_CMD} tool install --upgrade --no-progress{extras}"

    already_installed = {pkg.lower(): version for pkg, version in host.get_fact(UvTools).items()}

    # uv tool install supports only one package name at a time
    if tools:
        for tool in [tools] if isinstance(tools, str) else tools:
            if (pkg_info := PkgInfo.from_pep508(tool)) is None:
                continue  # PkgInfo.from_pep508 logged a warning
            yield from ensure_packages(
                host,
                [pkg_info],
                already_installed,
                present,
                install_command=install_command,
                uninstall_command=uninstall_command,
                upgrade_command=upgrade_command,
                latest=latest,
            )
    else:
        host.noop("no tools requested to be (un)installed")


@operation()
def tools_upgrade_all(*, extra_args: str | list[str] | None = None):
    """
    Upgrade all ``uv`` tools.

    + extra_args: zero or more additional arguments to ``uv``. Default None.
    """
    extras = addable_extras(extra_args)
    yield f"{UV_CMD} tool upgrade --all{extras}"


@operation()
def tools_update_shell():
    """
    Ensure that the ``uv`` tool executable directory is on the `PATH`.

    Noops if ``uv`` cannot determine a shell it supports.
    """
    uv_bin_dir = host.get_fact(UvToolBinDir)
    if uv_bin_dir and uv_bin_dir in host.get_fact(server.Path).split(":"):
        host.noop(f"{UV_CMD} bin dir is already in the PATH")
    elif uv_bin_dir and host.get_fact(UvToolShellConfigured, bin_dir=uv_bin_dir):
        host.noop(f"{UV_CMD} bin dir is already configured in the shell startup files")
    else:
        uv_shell = str(host.get_fact(UvShell)) or "unknown"
        if uv_shell not in UV_SUPPORTED_SHELLS:
            host.noop(f"{UV_CMD} cannot determine a supported shell ({uv_shell})")
        else:
            yield f"{UV_CMD} tool update-shell"


@operation()
def venv(
    path: str,
    *,
    present: bool = True,
    python: str | None = None,
    allow_existing: bool = False,
    clear_existing: bool = False,
    link_mode: Literal["clone", "copy", "hardlink", "symlink"] | None = None,
    seed: bool = False,
    site_packages: bool = False,
    extra_args: str | list[str] | None = None,
    on_mismatch: Literal["warn", "recreate", "ignore"] = "warn",
):
    """
    Add/remove a Python venv in the specified location.

    + path: where to create the venv
    + present: whether the venv should be created or removed.  Default True
    + python: Python interpreter to use. Defaults to not specified.
    + allow_existing: allow (and retain) existing files in the venv directory. Default False
    + clear_existing: remove all existing files in the venv directory. Default False
    + seed: whether to seed the venv with ``pip``, and pre-3.12, ``setuptools`` and ``wheel``.
      Default False
    + site_packages: give the venv access to the global site-packages. Default False
    + link_mode: method to use when installing seed packages: clone, copy, hardlink or symlink.
      Default is platform-dependent
    + extra_args: zero or more additional arguments to the `'uv`' command
    + on_mismatch: what to do with an existing venv whose Python version differs from
      ``python``: ``warn`` keeps it and logs a warning, ``recreate`` deletes and recreates it,
      ``ignore`` skips the check. Default warn

    Existing venvs:
        A venv whose interpreter can no longer be executed, typically because the Python it
        was created from was upgraded or removed, is replaced with ``uv venv --clear``. When
        ``python`` is given, the major.minor version it resolves to is also compared with the
        interpreter inside the venv, and ``on_mismatch`` decides what happens when they differ.
        Set ``on_mismatch="ignore"`` to skip both checks.

    **Example:**

    .. code:: python

        uv.venv(
            name="Create a venv",
            path="/my/projects/useful-project/.venv",
        )
    """
    #    https://docs.astral.sh/uv/reference/cli/#uv-venv

    exists = host.get_fact(File, path=f"{path}/bin/activate")

    if present:
        if allow_existing and clear_existing:
            raise ValueError("allow_existing and clear_existing cannot both be set")
        if len(str(path).strip()) == 0:
            raise ValueError("must provide path in which .venv is to be created")
        recreate = False
        if exists:
            reason = None
            if on_mismatch != "ignore":
                current = host.get_fact(PythonVersion, python=f"{path}/bin/python")
                wanted, missing_tool = None, None
                if current is not None and python is not None:
                    if host.get_fact(server.Which, command=UV_CMD) is None:
                        missing_tool = UV_CMD
                    else:
                        wanted = host.get_fact(UvPythonVersion, request=python)
                recreate, reason = check_existing_venv(
                    f"venv at {path}", current, wanted, python, on_mismatch, missing_tool
                )

            if not recreate:
                host.noop(f"venv already exists at {path}" + (f" but {reason}" if reason else ""))
                return

            logger.info(f"venv at {path}: {reason}, recreating")

        cmd_list: list[str | QuoteString] = [UV_CMD, "venv"]
        if recreate or clear_existing:
            cmd_list.append("--clear")
        elif allow_existing:
            cmd_list.append("--allow-existing")
        if seed:
            cmd_list.append("--seed")
        if link_mode:
            cmd_list.extend(["--link-mode", QuoteString(link_mode)])
        if site_packages:
            cmd_list.append("--site-packages")
        if python:
            cmd_list.extend(["--python", QuoteString(python)])
        if isinstance(extra_args, str):
            # Several arguments in one string, as in the other uv operations
            cmd_list.append(extra_args)
        else:
            cmd_list.extend(QuoteString(e) for e in extra_args or [])
        cmd_list.append(QuoteString(path))
        yield StringCommand(*cmd_list)
    else:
        if not exists:
            host.noop(f"venv does not exist at {path}")
        else:
            yield from files.directory._inner(path, present=False)  # noqa: SLF001


@operation()
def sync(
    directory: str,
    *,
    extras: str | list[str] | None = None,
    groups: str | list[str] | None = None,
    no_dev: bool = False,
    locked: bool = False,
    frozen: bool = False,
    python: str | None = None,
    no_editable: bool = False,
    link_mode: Literal["clone", "copy", "hardlink", "symlink"] | None = None,
    compile_bytecode: bool = False,
    extra_args: str | list[str] | None = None,
):
    """
    Make a project's environment match its lockfile using ``uv sync``.

    + directory: project directory holding ``pyproject.toml``
    + extras: optional dependencies (extras) to include, one ``--extra`` each. Default None.
    + groups: dependency groups to include besides the default ones, one ``--group`` each.
      Default None.
    + no_dev: leave out the ``dev`` dependency group. Default False.
    + locked: fail rather than update an outdated ``uv.lock``. Default False.
    + frozen: install from ``uv.lock`` as it is, without checking it against
      ``pyproject.toml``. Default False.
    + python: Python interpreter to use for the environment. Defaults to not specified.
    + no_editable: install editable dependencies, the project and its workspace members
      included, as regular packages. Default False.
    + link_mode: method to use when installing packages: clone, copy, hardlink or symlink.
      Default is platform-dependent
    + compile_bytecode: compile the installed Python files to bytecode. Default False.
    + extra_args: an additional argument or list of arguments to ``uv sync``. Default None.

    Note:
        The sync is skipped when ``uv sync --check``, given the same arguments, finds the
        environment and ``uv.lock`` up to date - with ``frozen``, the environment alone.
        Pass ``frozen`` rather than setting ``UV_FROZEN``: the check does not honour the
        variable, so an outdated ``uv.lock`` would make the sync run every time. uv gained
        ``--check`` in 0.6.10; older versions sync every time.

    Environment:
        uv syncs exactly: it creates ``.venv`` in the project when missing, and removes
        packages the lockfile and the chosen extras and groups do not ask for. To use an
        environment elsewhere, pass ``UV_PROJECT_ENVIRONMENT`` through ``_env``.

    **Examples:**

    .. code:: python

        uv.sync(
            name="Install the app's locked dependencies",
            directory="/opt/app",
            locked=True,
        )

        uv.sync(
            name="Install the app with its postgres extra, without the dev tools",
            directory="/opt/app",
            extras="postgres",
            no_dev=True,
            link_mode="hardlink",
        )
    """

    if locked and frozen:
        raise OperationError("`locked` and `frozen` cannot both be set")

    args = [
        *_flag_per_name("--extra", "extras", extras),
        *_flag_per_name("--group", "groups", groups),
    ]
    if no_dev:
        args.append("--no-dev")
    if locked:
        args.append("--locked")
    if frozen:
        args.append("--frozen")
    if python is not None:
        args.extend(("--python", python))
    if no_editable:
        args.append("--no-editable")
    if link_mode is not None:
        args.extend(("--link-mode", link_mode))
    if compile_bytecode:
        args.append("--compile-bytecode")
    if extra_args is not None:
        args.extend([extra_args] if isinstance(extra_args, str) else extra_args)

    # A plain check passes with uv.lock still to be rewritten. Looked up in args because
    # extra_args may carry either flag, and uv rejects the two together.
    lock_checked = "--locked" in args or "--frozen" in args
    check_args = args if lock_checked else [*args, "--locked"]

    if host.get_fact(UvProjectInSync, directory=directory, args=check_args):
        host.noop(f"project in {directory} is in sync")
        return

    yield StringCommand(
        UV_CMD,
        "sync",
        "--no-progress",
        "--directory",
        QuoteString(directory),
        *(QuoteString(arg) for arg in args),
    )
