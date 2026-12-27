"""
Manage Nix packages with ``nix profile``, Nix channels and the Nix store.
Needs Nix 2.20 or later. See https://nixos.org/
"""

from __future__ import annotations

from typing import Any

from pyinfra import host
from pyinfra.api import OperationError, QuoteString, StringCommand, operation
from pyinfra.facts.nix import NIX_FEATURES_FLAG, NixChannels, NixProfileElements


def _profile_args(profile: str | None) -> list[str | QuoteString]:
    return ["--profile", QuoteString(profile)] if profile is not None else []


def _element_name(package: str) -> str:
    # ``nix profile`` names elements after the last part of the attribute path:
    # ``nixpkgs#python3Packages.requests`` is installed as ``requests``.
    return package.rsplit("#", 1)[-1].rsplit(".", 1)[-1]


def _normalize_flake_url(flake: str) -> str:
    # ``nix profile list`` reports registry names as ``flake:<name>`` and
    # absolute paths as ``path:<path>``.
    if flake.startswith("/"):
        return f"path:{flake}"
    if ":" not in flake:
        return f"flake:{flake}"
    return flake


def _matches_source(element: dict[str, Any], flake: str, attr: str) -> bool:
    if _normalize_flake_url(flake) not in (element.get("original_url"), element.get("url")):
        return False
    attr_path = element.get("attr_path") or ""
    return attr_path == attr or attr_path.endswith(f".{attr}")


@operation()
def packages(
    packages: str | list[str] | None = None,
    present: bool = True,
    flake: str = "nixpkgs",
    profile: str | None = None,
):
    """
    Install/remove packages in a ``nix profile``.

    + packages: list of packages to ensure, as attribute names or full flake refs
    + present: whether the packages should be installed
    + flake: flake used for packages given without one (``<flake>#<package>``)
    + profile: path of the profile to manage, defaults to the user profile

    Packages are matched against profile elements by name, which is the last
    part of their attribute path, so ``python3Packages.requests`` matches
    ``requests``. When installing, an element of the same name from another
    flake or attribute is replaced. When removing, a package given as a full
    flake ref is only removed if it was installed from that ref, while a plain
    name removes the element whatever its source. Use ``nix.upgrade`` to upgrade
    installed packages.

    **Examples:**

    .. code:: python

        from pyinfra.operations import nix
        nix.packages(
            name="Install htop and ripgrep",
            packages=["htop", "ripgrep"],
        )

        nix.packages(
            name="Install hello from a pinned nixpkgs",
            packages=["github:NixOS/nixpkgs/nixos-24.05#hello"],
        )

        nix.packages(
            name="Remove hello",
            packages="hello",
            present=False,
        )
    """

    if packages is None:
        return
    if isinstance(packages, str):
        packages = [packages]

    elements = host.get_fact(NixProfileElements, profile=profile)

    install_packages: list[str] = []
    remove_packages: list[str] = []

    for package in packages:
        element_name = _element_name(package)
        flake_ref = package if "#" in package else f"{flake}#{package}"
        package_flake, package_attr = flake_ref.rsplit("#", 1)
        element = elements.get(element_name)

        if present:
            if element is None:
                install_packages.append(flake_ref)
            elif not _matches_source(element, package_flake, package_attr):
                remove_packages.append(element_name)
                install_packages.append(flake_ref)
            elif element.get("versions"):
                versions = ", ".join(element["versions"])
                host.noop(f"package {element_name} is installed ({versions})")
            else:
                host.noop(f"package {element_name} is installed")
        elif element is None:
            host.noop(f"package {element_name} is not installed")
        elif "#" in package and not _matches_source(element, package_flake, package_attr):
            host.noop(f"package {element_name} is installed from another source")
        else:
            remove_packages.append(element_name)

    if remove_packages:
        yield StringCommand(
            f"nix {NIX_FEATURES_FLAG} profile remove",
            *_profile_args(profile),
            *[QuoteString(package) for package in remove_packages],
        )

    if install_packages:
        yield StringCommand(
            f"nix {NIX_FEATURES_FLAG} profile install",
            *_profile_args(profile),
            *[QuoteString(package) for package in install_packages],
        )


@operation(is_idempotent=False)
def upgrade(
    packages: str | list[str] | None = None,
    profile: str | None = None,
):
    """
    Upgrade packages in a ``nix profile``. Nix cannot tell cheaply whether an
    upgrade is available, so this always runs.

    + packages: profile elements to upgrade, defaults to all of them
    + profile: path of the profile to manage, defaults to the user profile

    **Example:**

    .. code:: python

        from pyinfra.operations import nix
        nix.upgrade(
            name="Upgrade all Nix profile packages",
        )
    """

    if isinstance(packages, str):
        packages = [packages]

    targets: list[str | QuoteString] = (
        [QuoteString(package) for package in packages] if packages is not None else ["--all"]
    )

    yield StringCommand(
        f"nix {NIX_FEATURES_FLAG} profile upgrade",
        *_profile_args(profile),
        *targets,
    )


@operation()
def channel(
    channel: str,
    url: str | None = None,
    present: bool = True,
):
    """
    Add/remove a Nix channel. Run ``nix.update`` afterwards to fetch it.

    + channel: name of the channel
    + url: URL of the channel, required when present
    + present: whether the channel should exist

    **Example:**

    .. code:: python

        from pyinfra.operations import nix
        nix.channel(
            name="Add the nixpkgs unstable channel",
            channel="nixpkgs",
            url="https://nixos.org/channels/nixpkgs-unstable",
        )
    """

    channels = host.get_fact(NixChannels)
    current_url = channels.get(channel)

    if present:
        if url is None:
            raise OperationError("url is required when present=True")
        if current_url == url:
            host.noop(f"channel {channel} exists")
            return
        yield StringCommand("nix-channel --add", QuoteString(url), QuoteString(channel))
        return

    if current_url is None:
        host.noop(f"channel {channel} does not exist")
        return
    yield StringCommand("nix-channel --remove", QuoteString(channel))


@operation(is_idempotent=False)
def update():
    """
    Update all Nix channels.
    """

    yield "nix-channel --update"


@operation(is_idempotent=False)
def gc(
    delete_old: bool = False,
    delete_older_than: str | None = None,
):
    """
    Collect garbage in the Nix store.

    + delete_old: delete all old generations of profiles first
    + delete_older_than: delete generations older than this period first, ie ``30d``

    **Example:**

    .. code:: python

        from pyinfra.operations import nix
        nix.gc(
            name="Delete generations older than 30 days and collect garbage",
            delete_older_than="30d",
        )
    """

    if delete_old and delete_older_than is not None:
        raise OperationError("delete_old and delete_older_than cannot be used together")

    command: list[str | QuoteString] = ["nix-collect-garbage"]
    if delete_old:
        command.append("--delete-old")
    if delete_older_than is not None:
        command += ["--delete-older-than", QuoteString(delete_older_than)]

    yield StringCommand(*command)
