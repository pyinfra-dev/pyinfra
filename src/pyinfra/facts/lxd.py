from __future__ import annotations

import json

from typing_extensions import override

from pyinfra.api import FactBase


class LxdContainers(FactBase):
    """
    Returns a list of running LXD containers
    """

    @override
    def command(self) -> str:
        return "lxc list --format json --fast"

    @override
    def requires_command(self) -> str:
        return "lxc"

    default = list

    @override
    def process(self, output):
        raw = "\n".join(output).strip()
        if not raw:
            return []
        return json.loads(raw)
