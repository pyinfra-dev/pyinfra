from __future__ import annotations

import json
import re
from typing import Any

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand

from .util.packages import PackageInfo, build_package_map

NIX_FEATURES_FLAG = "--extra-experimental-features 'nix-command flakes'"

# Store path names are ``<hash>-<name>-<version>[-<output>]``. Non default
# outputs add a suffix that is not part of the version.
_OUTPUT_NAMES = {"bin", "dev", "devdoc", "doc", "info", "lib", "man", "out", "static"}

# Same rule as ``builtins.parseDrvName``: the version starts after the first
# dash that is not followed by a letter.
_VERSION_SPLIT_RE = re.compile(r"-(?![a-zA-Z])")


def parse_store_path_version(store_path: str, outputs: set[str] | None = None) -> str | None:
    name = store_path.rstrip("/").rsplit("/", 1)[-1]
    name = name.split("-", 1)[1] if "-" in name else ""

    suffix = name.rsplit("-", 1)
    if len(suffix) == 2 and suffix[1] in _OUTPUT_NAMES | (outputs or set()):
        name = suffix[0]

    parts = _VERSION_SPLIT_RE.split(name, maxsplit=1)
    if len(parts) != 2 or not parts[1]:
        return None
    return parts[1]


def _profile_list_command(profile: str | None) -> StringCommand:
    command: list[str | QuoteString] = [f"nix {NIX_FEATURES_FLAG} profile list --json"]
    if profile is not None:
        command += ["--profile", QuoteString(profile)]
    return StringCommand(*command)


def _parse_profile_elements(output: list[str]) -> dict[str, dict[str, Any]]:
    raw = "".join(output).strip()
    if not raw:
        return {}

    data = json.loads(raw)
    elements = data.get("elements", {})
    if not isinstance(elements, dict):
        raise ValueError("nix profile list format is not supported, Nix 2.20 or later is needed")
    return elements


def _element_versions(element: dict[str, Any]) -> set[str]:
    outputs = set(element.get("outputs") or [])
    return {
        version
        for store_path in element.get("storePaths", [])
        if (version := parse_store_path_version(store_path, outputs)) is not None
    }


class NixProfilePackages(FactBase[dict[str, PackageInfo]]):
    """
    Returns a map of packages installed in a ``nix profile`` to ``PackageInfo``.
    Keys are the profile element names. Needs Nix 2.20 or later. Nix has no
    cheap way to check for upgrades, so every entry is ``INSTALLED``.

    + profile: path of the profile to read, defaults to the user profile

    .. code:: python

        {
            "hello": PackageInfo(
                name="hello",
                installed_versions=("2.12.1",),
                available_version=None,
                status=PackageStatus.INSTALLED,
            ),
        }
    """

    default = dict

    @override
    def requires_command(self, profile: str | None = None) -> str:
        return "nix"

    @override
    def command(self, profile: str | None = None) -> StringCommand:
        return _profile_list_command(profile)

    @override
    def process(self, output: list[str]) -> dict[str, PackageInfo]:
        return build_package_map(
            {
                name: _element_versions(element)
                for name, element in _parse_profile_elements(output).items()
            }
        )


class NixProfileElements(FactBase[dict[str, dict[str, Any]]]):
    """
    Returns a map of ``nix profile`` element names to where they were installed
    from. Needs Nix 2.20 or later.

    + profile: path of the profile to read, defaults to the user profile

    .. code:: python

        {
            "hello": {
                "original_url": "flake:nixpkgs",
                "url": "github:NixOS/nixpkgs/5ed627539ac84809c78b2dd6d26a5cebeb5ae269",
                "attr_path": "legacyPackages.x86_64-linux.hello",
                "versions": ["2.12.1"],
            },
        }
    """

    default = dict

    @override
    def requires_command(self, profile: str | None = None) -> str:
        return "nix"

    @override
    def command(self, profile: str | None = None) -> StringCommand:
        return _profile_list_command(profile)

    @override
    def process(self, output: list[str]) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "original_url": element.get("originalUrl"),
                "url": element.get("url"),
                "attr_path": element.get("attrPath"),
                "versions": sorted(_element_versions(element)),
            }
            for name, element in _parse_profile_elements(output).items()
        }


class NixChannels(FactBase[dict[str, str]]):
    """
    Returns a map of Nix channel names to URLs.

    .. code:: python

        {
            "nixpkgs": "https://nixos.org/channels/nixpkgs-unstable",
        }
    """

    default = dict

    @override
    def requires_command(self) -> str:
        return "nix-channel"

    @override
    def command(self) -> str:
        return "nix-channel --list"

    @override
    def process(self, output: list[str]) -> dict[str, str]:
        channels: dict[str, str] = {}
        for line in output:
            parts = line.split()
            if len(parts) == 2:
                channels[parts[0]] = parts[1]
        return channels
