from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand


class FlatpakBaseFact(FactBase):
    abstract = True

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "flatpak"


class FlatpakPackage(FlatpakBaseFact):
    """
    Returns information for an installed flatpak package

    .. code:: python

        {
            "id": "org.signal.Signal",
            "ref": "app/org.signal.Signal/x86_64/stable",
            "version": "7.12.0"
        }
    """

    default = dict
    _regexes = {
        "id": "^[ ]+ID:[ ]+(.*)$",
        "ref": r"^[ ]+Ref:[ ]+(.*)$",
        "version": r"^[ ]+Version:[ ]+([\w\d.-]+).*$",
    }

    @override
    def command(self, package: str) -> StringCommand:
        return StringCommand("flatpak info", QuoteString(package))

    @override
    def process(self, output):
        data = {}
        for line in output:
            for regex_name, regex in self._regexes.items():
                matches = re.match(regex, line)
                if matches:
                    data[regex_name] = matches.group(1)
                    break
        return data


class FlatpakPackages(FlatpakBaseFact):
    """
    Returns a list of installed flatpak packages:

    + user: use the current user's installation instead of Flatpak's default
    + app: only show applications without runtimes
    + system: use the system-wide installation. Cannot be combined with user=True.

    .. code:: python

        [
            "org.gnome.Platform",
            "org.kde.Platform",
            "org.kde.Sdk",
            "org.libreoffice.LibreOffice",
            "org.videolan.VLC"
        ]
    """

    default = list

    @override
    def command(self, user: bool = False, app: bool = False, system: bool = False) -> str:
        if user and system:
            raise ValueError("user and system are mutually exclusive")

        scope = "--user " if user else "--system " if system else ""
        app_value = "--app " if app else ""
        return f"flatpak list {scope}{app_value}--columns=application"

    @override
    def process(self, output: list[str]) -> list[str]:
        return [flatpak for i, flatpak in enumerate(output) if i > 1 or flatpak != "Application ID"]
