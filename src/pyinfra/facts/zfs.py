"""
Gather information about ZFS filesystems.
"""

from typing_extensions import override

from pyinfra.api import FactBase, ShortFactBase


def _process_zfs_props_table(output):
    datasets: dict = {}
    for line in output:
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        dataset, property = parts[0], parts[1]
        value = "\t".join(parts[2:-1])
        if dataset not in datasets:
            datasets[dataset] = {}
        datasets[dataset][property] = value
    return datasets


class ZfsPools(FactBase):
    @override
    def command(self) -> str:
        return "zpool get -H all"

    @override
    def requires_command(self) -> str:
        return "zpool"

    default = dict

    @override
    def process(self, output):
        return _process_zfs_props_table(output)


class ZfsDatasets(FactBase):
    @override
    def requires_command(self) -> str:
        return "zfs"

    default = dict

    @override
    def check_preconditions(self, state, host):
        from pyinfra.facts.server import KernelModules

        modules = host.get_fact(KernelModules) or {}
        if "zfs" not in modules and "zfs.ko" not in modules:
            return "kernel module 'zfs' is not loaded"

    @override
    def command(self) -> str:
        return "zfs get -H all"

    @override
    def process(self, output):
        return _process_zfs_props_table(output)


class ZfsFilesystems(ShortFactBase):
    fact = ZfsDatasets

    @override
    def process_data(self, data):
        return {name: props for name, props in data.items() if props.get("type") == "filesystem"}


class ZfsSnapshots(ShortFactBase):
    fact = ZfsDatasets

    @override
    def process_data(self, data):
        return {name: props for name, props in data.items() if props.get("type") == "snapshot"}


class ZfsVolumes(ShortFactBase):
    fact = ZfsDatasets

    @override
    def process_data(self, data):
        return {name: props for name, props in data.items() if props.get("type") == "volume"}


# TODO: remove these in v4! Or flip the convention and remove all the other fact prefixes!
Pools = ZfsPools
Datasets = ZfsDatasets
Filesystems = ZfsFilesystems
Snapshots = ZfsSnapshots
Volumes = ZfsVolumes
