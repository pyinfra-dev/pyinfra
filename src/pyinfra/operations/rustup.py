"""
Manage Rust toolchains, their targets and components with ``rustup``.
See https://rust-lang.github.io/rustup/

Rustup keeps its toolchains per user, so run these operations as the user that
owns them. A rustup installed by ``rustup-init`` lives in ``~/.cargo/bin``,
which is not on the ``PATH`` of the shell pyinfra runs: add it with ``_env``,
like ``_env={"PATH": "/root/.cargo/bin:/usr/bin:/bin"}``.
"""

from __future__ import annotations

from collections.abc import Iterator

from pyinfra import host
from pyinfra.api import QuoteString, StringCommand, operation
from pyinfra.facts.rustup import (
    RustupComponents,
    RustupTargets,
    RustupToolchain,
    RustupToolchains,
    parse_toolchain_name,
)


def _toolchain_args(toolchain: str | None) -> list[str | QuoteString]:
    return ["--toolchain", QuoteString(toolchain)] if toolchain is not None else []


def _host_matches(installed: str | None, wanted: str | None) -> bool:
    if wanted is None:
        return True
    if installed is None:
        return False
    # A wanted host may be partial, like the ``msvc`` of ``stable-msvc``.
    return f"-{wanted}-" in f"-{installed}-"


def _find_toolchains(
    toolchains: dict[str, RustupToolchain],
    toolchain: str | None,
) -> list[str]:
    if toolchain is None:
        return [name for name, installed in toolchains.items() if installed["default"]]

    channel, date, wanted_host = parse_toolchain_name(toolchain)
    return [
        name
        for name, installed in toolchains.items()
        if installed["channel"] == channel
        and installed["date"] == date
        and _host_matches(installed["host"], wanted_host)
    ]


def _select_toolchain(toolchain: str | None) -> tuple[str | None, RustupToolchain | None]:
    # An installed toolchain is returned by its full name along with its details,
    # so that the toolchain inspected is the one changed.
    toolchains = host.get_fact(RustupToolchains)
    name = next(iter(_find_toolchains(toolchains, toolchain)), None)
    if name is None:
        return toolchain, None
    return name, toolchains[name]


def _ensure_items(
    item: str,
    names: str | list[str],
    current_names: set[str],
    toolchain: str | None,
    present: bool,
) -> Iterator[StringCommand]:
    if isinstance(names, str):
        names = [names]

    change_names: list[str] = []

    for name in names:
        if (name in current_names) == present:
            host.noop(f"{item} {name} is {'installed' if present else 'not installed'}")
        else:
            change_names.append(name)

    if change_names:
        yield StringCommand(
            f"rustup {item} {'add' if present else 'remove'}",
            *_toolchain_args(toolchain),
            *[QuoteString(name) for name in change_names],
        )


@operation()
def toolchains(
    toolchains: str | list[str],
    present: bool = True,
    profile: str | None = None,
):
    """
    Install/remove rustup toolchains.

    + toolchains: toolchain or list of toolchains to ensure
    + present: whether the toolchains should be installed
    + profile: profile to install with (``minimal``, ``default`` or ``complete``), defaults
      to the one rustup is configured with

    An installed toolchain is left as it is: ``profile`` only applies to a new
    one, and ``rustup.update`` is what brings it up to date. A toolchain given
    without a host, like ``stable``, matches an installed one of any host.

    **Examples:**

    .. code:: python

        from pyinfra.operations import rustup
        rustup.toolchains(
            name="Install the stable and nightly toolchains",
            toolchains=["stable", "nightly"],
            profile="minimal",
        )

        rustup.toolchains(
            name="Remove the nightly toolchain",
            toolchains="nightly",
            present=False,
        )
    """

    if isinstance(toolchains, str):
        toolchains = [toolchains]

    current_toolchains = host.get_fact(RustupToolchains)

    install_toolchains: list[str] = []
    remove_toolchains: list[str] = []

    for toolchain in toolchains:
        is_installed = len(_find_toolchains(current_toolchains, toolchain)) > 0

        if present:
            if is_installed:
                host.noop(f"toolchain {toolchain} is installed")
            else:
                install_toolchains.append(toolchain)
        elif is_installed:
            remove_toolchains.append(toolchain)
        else:
            host.noop(f"toolchain {toolchain} is not installed")

    if install_toolchains:
        install_command: list[str | QuoteString] = ["rustup toolchain install --no-self-update"]
        if profile is not None:
            install_command += ["--profile", QuoteString(profile)]
        yield StringCommand(
            *install_command,
            *[QuoteString(toolchain) for toolchain in install_toolchains],
        )

    if remove_toolchains:
        yield StringCommand(
            "rustup toolchain uninstall",
            *[QuoteString(toolchain) for toolchain in remove_toolchains],
        )


@operation()
def default(toolchain: str):
    """
    Set the default rustup toolchain.

    + toolchain: toolchain to make the default

    Rustup installs the toolchain when it is missing. Use ``rustup.toolchains``
    first to choose the profile it is installed with.

    **Example:**

    .. code:: python

        from pyinfra.operations import rustup
        rustup.default(
            name="Use the stable toolchain by default",
            toolchain="stable",
        )
    """

    current_toolchains = host.get_fact(RustupToolchains)

    if any(
        current_toolchains[name]["default"]
        for name in _find_toolchains(current_toolchains, toolchain)
    ):
        host.noop(f"toolchain {toolchain} is the default")
        return

    yield StringCommand("rustup default", QuoteString(toolchain))


@operation()
def targets(
    targets: str | list[str],
    toolchain: str | None = None,
    present: bool = True,
):
    """
    Add/remove the targets of a rustup toolchain.

    + targets: target or list of targets to ensure
    + toolchain: toolchain to manage, defaults to the default toolchain
    + present: whether the targets should be installed

    **Example:**

    .. code:: python

        from pyinfra.operations import rustup
        rustup.targets(
            name="Add the wasm target to the stable toolchain",
            targets=["wasm32-unknown-unknown"],
            toolchain="stable",
        )
    """

    toolchain, installed_toolchain = _select_toolchain(toolchain)

    # Rustup 1.28 and later would install a missing toolchain to list its targets
    current_targets: set[str] = set()
    if installed_toolchain is not None:
        current_targets = set(host.get_fact(RustupTargets, toolchain=toolchain))

    yield from _ensure_items("target", targets, current_targets, toolchain, present)


@operation()
def components(
    components: str | list[str],
    toolchain: str | None = None,
    present: bool = True,
):
    """
    Add/remove the components of a rustup toolchain.

    + components: component or list of components to ensure
    + toolchain: toolchain to manage, defaults to the default toolchain
    + present: whether the components should be installed

    Name components as ``rustup component add`` takes them, like ``clippy`` or
    ``rust-src``. The standard library of another target is better managed as a
    target, with ``rustup.targets``.

    **Example:**

    .. code:: python

        from pyinfra.operations import rustup
        rustup.components(
            name="Add clippy and the Rust sources to the nightly toolchain",
            components=["clippy", "rust-src"],
            toolchain="nightly",
        )
    """

    toolchain, installed_toolchain = _select_toolchain(toolchain)

    # Rustup 1.28 and later would install a missing toolchain to list its components
    current_components: set[str] = set()
    if installed_toolchain is not None:
        current_components = set(host.get_fact(RustupComponents, toolchain=toolchain))
        if installed_toolchain["host"] is not None:
            # Most are listed with the toolchain host, like clippy-x86_64-unknown-linux-gnu
            host_suffix = f"-{installed_toolchain['host']}"
            current_components |= {name.removesuffix(host_suffix) for name in current_components}

    yield from _ensure_items("component", components, current_components, toolchain, present)


@operation(is_idempotent=False)
def update(
    toolchains: str | list[str] | None = None,
    self_update: bool = False,
):
    """
    Update rustup toolchains. Rustup has to ask the network whether an update is
    available, so this always runs.

    + toolchains: toolchain or list of toolchains to update, defaults to all of them
    + self_update: whether to update rustup itself as well

    **Example:**

    .. code:: python

        from pyinfra.operations import rustup
        rustup.update(
            name="Update all Rust toolchains",
        )
    """

    if isinstance(toolchains, str):
        toolchains = [toolchains]

    if toolchains is not None and len(toolchains) == 0:
        host.noop("no toolchains to update")
        return

    update_command: list[str | QuoteString] = ["rustup update"]
    if not self_update:
        update_command.append("--no-self-update")
    if toolchains is not None:
        update_command += [QuoteString(toolchain) for toolchain in toolchains]

    yield StringCommand(*update_command)
