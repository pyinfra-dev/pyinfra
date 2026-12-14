from unittest import TestCase

from pyinfra.facts import openwrt as openwrt_facts
from pyinfra.facts import opkg
from pyinfra.facts.openwrt import opkg as openwrt_opkg
from pyinfra.operations import openwrt as openwrt_operations


class TestOpenWrtDeferredImports(TestCase):
    def test_fact_attributes_keep_their_identity(self):
        assert openwrt_facts.OpenWrtFeature is openwrt_facts.OpenWrtFeature
        assert openwrt_facts.OpenWrtHasFeature is openwrt_facts.OpenWrtHasFeature

    def test_operation_attributes_keep_their_identity(self):
        assert callable(openwrt_operations.update)
        assert callable(openwrt_operations.packages)
        assert openwrt_operations.packages is openwrt_operations.packages
        assert openwrt_operations.update is openwrt_operations.update

    def test_legacy_opkg_result_types(self):
        assert opkg.OpkgConfInfo is openwrt_opkg.OpkgConfInfo
        assert opkg.OpkgFeedInfo is openwrt_opkg.OpkgFeedInfo
        assert opkg.OpkgPkgUpgradeInfo is openwrt_opkg.OpkgPkgUpgradeInfo
