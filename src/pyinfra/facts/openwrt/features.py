"""
Provides a fact that tells whether a host supports an OpenWrt feature or not.

    + whether the host uses ``apk`` (vs. ``opkg``)
    + whether the host has ``DSA`` (vs. ``swconfig``)
    + whether the host has ``FW4`` (and ``nftables`` vs. ``FW3/iptables``)
"""

from __future__ import annotations

from enum import Enum, unique

from typing_extensions import override

from pyinfra.api import FactBase


@unique
class OpenWrtFeature(Enum):
    USES_APK = "uses_apk"
    HAS_DSA = "has_dsa"
    HAS_FW4 = "has_fw4"


_FEATURE_CHECKS = {
    OpenWrtFeature.USES_APK: "command -v apk >/dev/null",
    # The DSA conduit exposes its tagging protocol in sysfs.
    OpenWrtFeature.HAS_DSA: "ls /sys/class/net/*/dsa/tagging >/dev/null 2>&1",
    OpenWrtFeature.HAS_FW4: "command -v fw4 >/dev/null",
}


class OpenWrtHasFeature(FactBase[bool]):
    """
    Returns whether the requested feature is available on this OpenWrt device.

    .. code:: python
        from pyinfra.facts.openwrt import OpenWrtFeature, OpenWrtHasFeature

        if host.get_fact(OpenWrtHasFeature, OpenWrtFeature.HAS_DSA):
            # setup configuration using the Distributed Switching Architecture
        else:
            # setup configuration using swconfig
    """

    default = bool

    @override
    def command(self, feature: OpenWrtFeature | str) -> str:
        check = _FEATURE_CHECKS[OpenWrtFeature(feature)]
        return f"test -r /etc/openwrt_release && if {check}; then echo true; else echo false; fi"

    @override
    def process(self, output: list[str]) -> bool:
        return output == ["true"]
