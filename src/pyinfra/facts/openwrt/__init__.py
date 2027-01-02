"""
Facts specific to the [OpenWrt](https://www.openwrt.org) distribution.
"""

import importlib
from typing import Any

__ALL__ = {
    "OpenWrtFeature": "features.OpenWrtFeature",
    "OpenWrtHasFeature": "features.OpenWrtHasFeature",
    "opkg": "opkg",
    "ubus": "ubus",
}

__all__ = list(__ALL__.keys())


def __getattr__(name: str) -> Any:
    if name not in __ALL__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    pieces = __ALL__[name].split(".")
    module = importlib.import_module(f".{pieces[0]}", package=__name__)
    value = module if len(pieces) < 2 else getattr(module, pieces[1])
    globals()[name] = value
    return value
