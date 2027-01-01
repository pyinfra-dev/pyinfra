"""
The iptables modules handles iptables rules
"""

from __future__ import annotations

import shlex

from pyinfra import host
from pyinfra.api import QuoteString, StringCommand, operation
from pyinfra.api.exceptions import OperationError
from pyinfra.facts.iptables import (
    Ip6tablesChains,
    Ip6tablesRules,
    IptablesChains,
    IptablesRules,
    parse_extras,
)


@operation()
def chain(
    chain: str,
    present=True,
    table="filter",
    policy: str | None = None,
    version=4,
):
    """
    Add/remove/update iptables chains.

    + chain: the name of the chain
    + present: whether the chain should exist
    + table: the iptables table this chain should belong to
    + policy: the policy this table should have
    + version: whether to target iptables or ip6tables

    Policy:
        These can only be applied to system chains (FORWARD, INPUT, OUTPUT, etc).
    """

    chains = (
        host.get_fact(IptablesChains, table=table)
        if version == 4
        else host.get_fact(Ip6tablesChains, table=table)
    )

    base: list[str | QuoteString] = [
        "iptables" if version == 4 else "ip6tables",
        "-t",
        QuoteString(table),
    ]

    if not present:
        if chain in chains:
            yield StringCommand(*base, "-X", QuoteString(chain))
        else:
            host.noop(f"iptables chain {chain} does not exist")
        return

    if present:
        if chain not in chains:
            yield StringCommand(*base, "-N", QuoteString(chain))
        else:
            host.noop(f"iptables chain {chain} exists")

        if policy:
            if chain not in chains or chains[chain] != policy:
                yield StringCommand(*base, "-P", QuoteString(chain), QuoteString(policy))


@operation()
def rule(
    chain: str,
    jump: str,
    present: bool = True,
    table: str = "filter",
    append: bool = True,
    version: int = 4,
    # Core iptables filter arguments
    protocol: str | None = None,
    not_protocol: str | None = None,
    source: str | None = None,
    not_source: str | None = None,
    destination: str | None = None,
    not_destination: str | None = None,
    in_interface: str | None = None,
    not_in_interface: str | None = None,
    out_interface: str | None = None,
    not_out_interface: str | None = None,
    # After-rule arguments
    to_destination: str | None = None,
    to_source: str | None = None,
    to_ports: int | str | None = None,
    log_prefix: str | None = None,
    # Extras and extra shortcuts
    destination_port: int | None = None,
    source_port: int | None = None,
    comment: str | None = None,
    extras: str = "",
):
    """
    Add/remove iptables rules.

    + chain: the chain this rule should live in
    + jump: the target of the rule
    + table: the iptables table this rule should belong to
    + append: whether to append or insert the rule (if not present)
    + version: whether to target iptables or ip6tables

    Iptables args:

    + protocol/not_protocol: filter by protocol (tcp or udp)
    + source/not_source: filter by source IPs
    + destination/not_destination: filter by destination IPs
    + in_interface/not_in_interface: filter by incoming interface
    + out_interface/not_out_interface: filter by outgoing interface
    + to_destination: where to route to when jump=DNAT
    + to_source: where to route to when jump=SNAT
    + to_ports: where to route to when jump=REDIRECT
    + log_prefix: prefix for the log of this rule when jump=LOG

    Extras:

    + extras: a place to define iptables extension arguments (eg --limit, --physdev)
    + destination_port: destination port (requires protocol)
    + source_port: source port (requires protocol)
    + comment: rule comment

    **Examples:**

    .. code:: python

        from pyinfra.operations import iptables
        iptables.rule(
            name="Block SSH traffic",
            chain="INPUT",
            jump="DROP",
            destination_port=22,
        )

        iptables.rule(
            name="NAT traffic on from 8.8.8.8:53 to 8.8.4.4:8080",
            chain="PREROUTING",
            jump="DNAT",
            table="nat",
            source="8.8.8.8",
            destination_port=53,
            to_destination="8.8.4.4:8080",
        )
    """

    if isinstance(to_ports, int):
        to_ports = f"{to_ports}"

    # These are only shortcuts for extras
    if destination_port:
        extras = f"{extras} --dport {shlex.quote(str(destination_port))}"

    if source_port:
        extras = f"{extras} --sport {shlex.quote(str(source_port))}"

    if comment:
        extras = f"{extras} -m comment --comment {shlex.quote(comment)}"

    # Parse the extras string into a sorted list of [flag, value] pairs for comparison with the fact
    extras_list = parse_extras(shlex.split(extras))

    # When protocol is set, the extension is automagically added by iptables (which shows
    # in iptables-save): http://ipset.netfilter.org/iptables-extensions.man.html
    if protocol:
        protocol = protocol.lower()
        extras_list.append(["-m", protocol])
        extras_list.sort()

    # --dport and --sport do not work without a protocol (because they need -m [tcp|udp]
    elif destination_port or source_port:
        raise OperationError(
            "iptables cannot filter by destination_port/source_port without a protocol",
        )

    # Verify NAT arguments, --to-destination only w/table=nat, jump=DNAT
    if to_destination and (table != "nat" or jump != "DNAT"):
        raise OperationError(
            "iptables only supports to_destination on the nat table and the DNAT jump "
            f"(table={table}, jump={jump})",
        )

    # As above, --to-source only w/table=nat, jump=SNAT
    if to_source and (table != "nat" or jump != "SNAT"):
        raise OperationError(
            "iptables only supports to_source on the nat table and the SNAT jump "
            f"(table={table}, jump={jump})",
        )

    # As above, --to-ports only w/table=nat, jump=REDIRECT
    if to_ports and (table != "nat" or jump != "REDIRECT"):
        raise OperationError(
            "iptables only supports to_ports on the nat table and the REDIRECT jump "
            f"(table={table}, jump={jump})",
        )

    # --log-prefix is only supported with jump=LOG
    if log_prefix and jump != "LOG":
        raise OperationError(
            f"iptables only supports log_prefix with the LOG jump (jump={jump})",
        )

    definition = {
        "chain": chain,
        "jump": jump,
        "protocol": protocol,
        "source": source,
        "destination": destination,
        "in_interface": in_interface,
        "out_interface": out_interface,
        "not_protocol": not_protocol,
        "not_source": not_source,
        "not_destination": not_destination,
        "not_in_interface": not_in_interface,
        "not_out_interface": not_out_interface,
        # These go *after* the jump argument
        "log_prefix": log_prefix,
        "to_destination": to_destination,
        "to_source": to_source,
        "to_ports": to_ports,
        "extras": sorted(extras_list),
    }

    # iptables-save always prints a mask, also for a single host
    host_mask = 32 if version == 4 else 128

    definition = {
        key: (
            f"{value}/{host_mask}"
            if (
                key in ("source", "not_source", "destination", "not_destination")
                and "/" not in value
            )
            else value
        )
        for key, value in definition.items()
        if value
    }

    rules = (
        host.get_fact(IptablesRules, table=table)
        if version == 4
        else host.get_fact(Ip6tablesRules, table=table)
    )

    action = None

    # Definition doesn't exist and we want it
    if present:
        if definition not in rules:
            action = "-A" if append else "-I"
        else:
            host.noop(f"iptables {chain} rule exists")
            return

    # Definition exists and we don't want it
    if not present:
        if definition in rules:
            action = "-D"
        else:
            host.noop(f"iptables {chain} rule does not exists")
            return

    # Are we adding/removing a rule? Lets build it
    if action:
        # `extras` is a raw, multi-token passthrough of iptables extension args, so it
        # is left unquoted; every other value is user input wrapped in QuoteString.
        args: list[str | QuoteString] = [
            "iptables" if version == 4 else "ip6tables",
            # Add the table
            "-t",
            QuoteString(table),
            # Add the action and target chain
            action,
            QuoteString(chain),
        ]

        if protocol:
            args.extend(("-p", QuoteString(protocol)))

        if source:
            args.extend(("-s", QuoteString(source)))

        if destination:
            args.extend(("-d", QuoteString(destination)))

        if in_interface:
            args.extend(("-i", QuoteString(in_interface)))

        if out_interface:
            args.extend(("-o", QuoteString(out_interface)))

        if not_protocol:
            args.extend(("!", "-p", QuoteString(not_protocol.lower())))

        if not_source:
            args.extend(("!", "-s", QuoteString(not_source)))

        if not_destination:
            args.extend(("!", "-d", QuoteString(not_destination)))

        if not_in_interface:
            args.extend(("!", "-i", QuoteString(not_in_interface)))

        if not_out_interface:
            args.extend(("!", "-o", QuoteString(not_out_interface)))

        if extras:
            args.append(extras.strip())

        # Add the jump
        args.extend(("-j", QuoteString(jump)))

        if log_prefix:
            args.extend(("--log-prefix", QuoteString(log_prefix)))

        if to_destination:
            args.extend(("--to-destination", QuoteString(to_destination)))

        if to_source:
            args.extend(("--to-source", QuoteString(to_source)))

        if to_ports:
            args.extend(("--to-ports", QuoteString(to_ports)))

        # Build the final iptables command
        yield StringCommand(*args)
