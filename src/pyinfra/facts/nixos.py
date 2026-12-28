from __future__ import annotations

import json
import re
from typing import Any, TypedDict

from typing_extensions import override

from pyinfra.api import FactBase

NIXOS_SYSTEM_PROFILE = "/nix/var/nix/profiles/system"

# ``nix-env --list-generations`` line: ``  42   2024-06-01 12:34:56   (current)``
_GENERATION_LINE_RE = re.compile(
    r"^\s*(\d+)\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*(\(current\))?\s*$"
)


class NixosVersionDict(TypedDict):
    nixos_version: str
    nixpkgs_revision: str | None
    configuration_revision: str | None


class NixosGeneration(TypedDict):
    generation: int
    date: str
    current: bool
    nixos_version: str | None
    kernel_version: str | None


class NixosVersion(FactBase[NixosVersionDict | None]):
    """
    Returns the NixOS version of the system.

    .. code:: python

        {
            "nixos_version": "24.05.20240601.5ed6275",
            "nixpkgs_revision": "5ed627539ac84809c78b2dd6d26a5cebeb5ae269",
            "configuration_revision": None,
        }
    """

    @override
    def requires_command(self) -> str:
        return "nixos-version"

    @override
    def command(self) -> str:
        return "nixos-version --json"

    @override
    def process(self, output: list[str]) -> NixosVersionDict | None:
        raw = "".join(output).strip()
        if not raw:
            return None

        data: dict[str, Any] = json.loads(raw)
        return {
            "nixos_version": data["nixosVersion"],
            "nixpkgs_revision": data.get("nixpkgsRevision"),
            "configuration_revision": data.get("configurationRevision"),
        }


class NixosGenerations(FactBase[list[NixosGeneration]]):
    """
    Returns the generations of the NixOS system profile, oldest first. Uses
    ``nixos-rebuild list-generations --json`` and falls back to ``nix-env`` on
    older releases, where ``nixos_version`` and ``kernel_version`` are ``None``.

    .. code:: python

        [
            {
                "generation": 42,
                "date": "2024-06-01 12:34:56",
                "current": True,
                "nixos_version": "24.05.20240601.5ed6275",
                "kernel_version": "6.6.32",
            },
        ]
    """

    default = list

    @override
    def requires_command(self) -> str:
        return "nixos-rebuild"

    @override
    def command(self) -> str:
        return (
            "nixos-rebuild list-generations --json 2>/dev/null"
            f" || nix-env --list-generations -p {NIXOS_SYSTEM_PROFILE}"
        )

    @override
    def process(self, output: list[str]) -> list[NixosGeneration]:
        raw = "".join(output).strip()
        if not raw:
            return []

        generations: list[NixosGeneration] = []

        if raw.startswith("["):
            for item in json.loads(raw):
                generations.append(
                    {
                        "generation": int(item["generation"]),
                        "date": item["date"],
                        "current": bool(item.get("current", False)),
                        "nixos_version": item.get("nixosVersion") or None,
                        "kernel_version": item.get("kernelVersion") or None,
                    }
                )
        else:
            for line in output:
                match = _GENERATION_LINE_RE.match(line)
                if match:
                    generations.append(
                        {
                            "generation": int(match.group(1)),
                            "date": match.group(2),
                            "current": match.group(3) is not None,
                            "nixos_version": None,
                            "kernel_version": None,
                        }
                    )

        return sorted(generations, key=lambda generation: generation["generation"])


class NixosCurrentSystem(FactBase[str | None]):
    """
    Returns the store path of the running NixOS system, ie
    ``/nix/store/<hash>-nixos-system-host-24.05.20240601.5ed6275``.
    """

    @override
    def command(self) -> str:
        return "! test -e /run/current-system || readlink /run/current-system"

    @override
    def process(self, output: list[str]) -> str | None:
        return output[0].strip() if output else None
