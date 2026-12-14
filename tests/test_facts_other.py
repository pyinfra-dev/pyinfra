from unittest import TestCase

from pyinfra.facts import openwrt as openwrt_facts
from pyinfra.facts.openwrt.features import Release, ReleaseRange
from pyinfra.operations import openwrt as openwrt_operations


class TestOpenWrtDeferredImports(TestCase):
    def test_fact_attributes_keep_their_identity(self):
        assert openwrt_facts.OpenWrtFeature is openwrt_facts.OpenWrtFeature
        assert openwrt_facts.OpenWrtHasFeature is openwrt_facts.OpenWrtHasFeature

    def test_operation_attributes_keep_their_identity(self):
        assert openwrt_operations.packages is openwrt_operations.packages
        assert openwrt_operations.update is openwrt_operations.update


class TestReleaseRangeInRange(TestCase):
    STD_RANGE = ReleaseRange(Release(3, 5), Release(11, 12))

    def test_major_in(self):
        assert self.STD_RANGE.contains(Release(5, 4))

    def test_major_below(self):
        assert not self.STD_RANGE.contains(Release(1, 99))

    def test_major_above(self):
        assert not self.STD_RANGE.contains(Release(99, 1))

    def test_major_equal_start_minor_above(self):
        assert self.STD_RANGE.contains(Release(3, 11))

    def test_major_equal_start_minor_equal(self):
        assert self.STD_RANGE.contains(Release(3, 5))

    def test_major_equal_start_minor_below(self):
        assert not self.STD_RANGE.contains(Release(3, 3))

    def test_major_equal_end_minor_above(self):
        assert not self.STD_RANGE.contains(Release(11, 15))

    def test_major_equal_end_minor_equal(self):
        assert self.STD_RANGE.contains(Release(11, 12))

    def test_major_equal_end_minor_below(self):
        assert self.STD_RANGE.contains(Release(11, 11))

    def test_major_below_end_start_none(self):
        assert ReleaseRange(None, Release(11, 12)).contains(Release(0, 0))

    def test_major_equal_end_start_none(self):
        assert ReleaseRange(None, Release(11, 12)).contains(Release(11, 12))

    def test_major_above_end_start_none(self):
        assert not ReleaseRange(None, Release(11, 12)).contains(Release(15, 15))
