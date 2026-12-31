from __future__ import annotations

import re
from typing import TypedDict

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand

# Toolchain names are ``<channel>[-<date>][-<host>]``, anything else is a custom
# toolchain. See https://rust-lang.github.io/rustup/concepts/toolchains.html
_TOOLCHAIN_NAME_RE = re.compile(
    r"^(?P<channel>stable|beta|nightly|\d+\.\d+(?:\.\d+)?(?:-beta(?:\.\d+)?)?)"
    r"(?:-(?P<date>\d{4}-\d{2}-\d{2}))?"
    r"(?:-(?P<host>.+))?$"
)

_DEFAULT_MARKER_RE = re.compile(r"\bdefault\b")


class RustupToolchain(TypedDict):
    channel: str
    date: str | None
    host: str | None
    default: bool


def parse_toolchain_name(name: str) -> tuple[str, str | None, str | None]:
    """
    Split a toolchain name into its channel, date and host. A custom toolchain
    is returned whole as the channel.
    """
    match = _TOOLCHAIN_NAME_RE.match(name)
    if match is None:
        return name, None, None
    return match["channel"], match["date"], match["host"]


def _list_installed_command(item: str, toolchain: str | None) -> StringCommand:
    command: list[str | QuoteString] = [f"rustup {item} list --installed"]
    if toolchain is not None:
        command += ["--toolchain", QuoteString(toolchain)]
    return StringCommand(*command)


class RustupToolchains(FactBase[dict[str, RustupToolchain]]):
    """
    Returns a dict of installed rustup toolchains, keyed by their full name. A
    custom toolchain has its whole name as the channel, and no date or host.

    .. code:: python

        {
            "stable-x86_64-unknown-linux-gnu": {
                "channel": "stable",
                "date": None,
                "host": "x86_64-unknown-linux-gnu",
                "default": True,
            },
            "nightly-2026-01-01-x86_64-unknown-linux-gnu": {
                "channel": "nightly",
                "date": "2026-01-01",
                "host": "x86_64-unknown-linux-gnu",
                "default": False,
            },
        }
    """

    default = dict

    @override
    def requires_command(self) -> str:
        return "rustup"

    @override
    def command(self) -> str:
        return "rustup toolchain list"

    @override
    def process(self, output: list[str]) -> dict[str, RustupToolchain]:
        toolchains: dict[str, RustupToolchain] = {}

        for line in output:
            line = line.strip()
            if not line or line == "no installed toolchains":
                continue

            # Markers follow the name: ``(active, default)``, or ``(default) (override)``
            # before rustup 1.28.
            name, _, markers = line.partition(" ")
            channel, date, host = parse_toolchain_name(name)
            toolchains[name] = {
                "channel": channel,
                "date": date,
                "host": host,
                "default": _DEFAULT_MARKER_RE.search(markers) is not None,
            }

        return toolchains


class RustupTargets(FactBase[list[str]]):
    """
    Returns a list of the targets installed for a rustup toolchain.

    + toolchain: toolchain to read, defaults to the active toolchain

    Rustup 1.28 and later installs the toolchain when it is missing, so only ask
    for one that ``RustupToolchains`` reports.

    .. code:: python

        [
            "wasm32-unknown-unknown",
            "x86_64-unknown-linux-gnu",
        ]
    """

    default = list

    @override
    def requires_command(self, toolchain: str | None = None) -> str:
        return "rustup"

    @override
    def command(self, toolchain: str | None = None) -> StringCommand:
        return _list_installed_command("target", toolchain)

    @override
    def process(self, output: list[str]) -> list[str]:
        return [name for line in output if (name := line.strip())]


class RustupComponents(FactBase[list[str]]):
    """
    Returns a list of the components installed for a rustup toolchain, named as
    rustup lists them: most carry the target they are built for.

    + toolchain: toolchain to read, defaults to the active toolchain

    Rustup 1.28 and later installs the toolchain when it is missing, so only ask
    for one that ``RustupToolchains`` reports.

    .. code:: python

        [
            "cargo-x86_64-unknown-linux-gnu",
            "rust-src",
            "rust-std-x86_64-unknown-linux-gnu",
            "rustc-x86_64-unknown-linux-gnu",
        ]
    """

    default = list

    @override
    def requires_command(self, toolchain: str | None = None) -> str:
        return "rustup"

    @override
    def command(self, toolchain: str | None = None) -> StringCommand:
        return _list_installed_command("component", toolchain)

    @override
    def process(self, output: list[str]) -> list[str]:
        return [name for line in output if (name := line.strip())]
