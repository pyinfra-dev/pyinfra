"""
Operations specific to the [OpenWrt](https://openwrt.org) distribution.
"""

from . import opkg
from .packages import packages, update

__all__ = ["opkg", "packages", "update"]
