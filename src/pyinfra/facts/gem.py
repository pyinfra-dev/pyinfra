from __future__ import annotations

import re

from typing_extensions import override

from pyinfra.api import FactBase


GEM_REGEX = r"^([a-zA-Z0-9\-\+\_\.]+)\s\((.+)\)$"


class GemPackages(FactBase):
    """
    Returns a dict of installed gem packages:

    .. code:: python

        {
            'package_name': ['version'],
        }
    """

    @override
    def command(self) -> str:
        return "gem list --local"

    @override
    def requires_command(self) -> str:
        return "gem"

    default = dict

    @override
    def process(self, output):
        # Lines look like ``name (1.0, default: 0.9, 0.8 x86_64-linux)``: a comma
        # separated list of versions, each optionally prefixed with ``default:``
        # and/or followed by a platform.
        packages: dict[str, set[str]] = {}

        for line in output:
            match = re.match(GEM_REGEX, line)
            if not match:
                continue

            name, versions = match.groups()
            for entry in versions.split(","):
                entry = entry.strip()
                if entry.startswith("default:"):
                    entry = entry[len("default:") :].strip()
                version = entry.split(" ")[0]
                if version:
                    packages.setdefault(name, set()).add(version)

        return packages
