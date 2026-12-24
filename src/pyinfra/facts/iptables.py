from __future__ import annotations

import shlex

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand
from pyinfra.api.exceptions import FactProcessError

# Mapping for iptables code arguments to variable names
IPTABLES_ARGS = {
    "-A": "chain",
    "-j": "jump",
    # Boolean matches
    "-p": "protocol",
    "-s": "source",
    "-d": "destination",
    "-i": "in_interface",
    "-o": "out_interface",
    # Logging
    "--log-prefix": "log_prefix",
    # NAT exit rules
    "--to-destination": "to_destination",
    "--to-source": "to_source",
    "--to-ports": "to_ports",
}


def parse_extras(tokens):
    """
    Parse a list of tokens into a sorted list of [flag, value] pairs.
    Tokens that don't start with "-" are joined as the value of the preceding flag.
    """

    extras = []
    current_flag = None
    current_values: list[str] = []

    for token in tokens:
        if token.startswith("-"):
            if current_flag is not None:
                extras.append([current_flag, " ".join(current_values)])
            current_flag = token
            current_values = []
        else:
            current_values.append(token)

    if current_flag is not None:
        extras.append([current_flag, " ".join(current_values)])

    return sorted(extras)


def parse_iptables_rule(line):
    """
    Parse one iptables rule. Returns a dict where each iptables code argument
    is mapped to a name using IPTABLES_ARGS.
    """

    bits = shlex.split(line)

    definition: dict = {}
    extra_tokens: list[str] = []

    key = None
    args: list[str] = []
    not_arg = False

    def add_args() -> None:
        arg_string = " ".join(args)

        if key and key in IPTABLES_ARGS:
            definition_key = f"not_{IPTABLES_ARGS[key]}" if not_arg else IPTABLES_ARGS[key]
            definition[definition_key] = arg_string
        elif key:
            extra_tokens.append(key)
            extra_tokens.extend(args)

    for bit in bits:
        if bit == "!":
            if key:
                add_args()
                args = []
                key = None

            not_arg = True

        elif bit.startswith("-"):
            if key:
                add_args()
                args = []
                not_arg = False

            key = bit

        else:
            args.append(bit)

    if key:
        add_args()

    if extra_tokens:
        definition["extras"] = parse_extras(extra_tokens)

    return definition


# iptables-nft cannot translate every native nftables construct back into
# iptables syntax. When a table contains such constructs, iptables-save prints
# a `# Table ... incompatible ... use 'nft' tool` marker line to stdout and
# exits 0, then either no dump at all (eg ct mark matches) or a misleading one
# (eg base chains at a non-standard priority show the wrong policy and omit
# rules). Parsing either would silently produce wrong fact data. See:
# https://bugzilla.netfilter.org/show_bug.cgi?id=1659
def check_nft_compatible(output: list[str]) -> None:
    """
    Raise if iptables-save warned that the table cannot be faithfully dumped
    in iptables syntax.
    """
    for line in output:
        # Only match iptables-save's own `# Table` lines: rule comments are
        # user-controlled and printed on `-A` lines
        if line.startswith("# Table") and "incompatible" in line and "'nft' tool" in line:
            raise FactProcessError(
                "iptables-save cannot faithfully dump this table: it contains native "
                "nftables constructs that do not translate back to iptables syntax "
                "(eg ct mark matches or base chains at a non-standard priority). "
                "Manage those with nft directly, or keep them out of "
                "iptables-managed tables. "
                "See https://bugzilla.netfilter.org/show_bug.cgi?id=1659",
            )


class IptablesRules(FactBase):
    """
    Returns a list of iptables rules for a specific table:

    .. code:: python

        [
            {
                "chain": "PREROUTING",
                "jump": "DNAT",
            },
        ]
    """

    default = list

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "iptables-save"

    @override
    def command(self, table: str = "filter") -> StringCommand:
        return StringCommand("iptables-save", "-t", QuoteString(table))

    @override
    def process(self, output):
        check_nft_compatible(output)

        rules = []

        for line in output:
            if line.startswith("-"):
                rules.append(parse_iptables_rule(line))

        return rules


class Ip6tablesRules(IptablesRules):
    """
    Returns a list of ip6tables rules for a specific table:

    .. code:: python

        [
            {
                "chain": "PREROUTING",
                "jump": "DNAT",
            },
        ]
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "ip6tables-save"

    @override
    def command(self, table: str = "filter") -> StringCommand:
        return StringCommand("ip6tables-save", "-t", QuoteString(table))


class IptablesChains(FactBase):
    """
    Returns a dict of iptables chains & policies:

    .. code:: python

        {
            "NAME": "POLICY",
        }
    """

    default = dict

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "iptables-save"

    @override
    def command(self, table: str = "filter") -> StringCommand:
        return StringCommand("iptables-save", "-t", QuoteString(table))

    @override
    def process(self, output):
        check_nft_compatible(output)

        chains = {}

        for line in output:
            if line.startswith(":"):
                line = line[1:]

                name, policy, _ = line.split()
                chains[name] = policy

        return chains


class Ip6tablesChains(IptablesChains):
    """
    Returns a dict of ip6tables chains & policies:

    .. code:: python

        {
            "NAME": "POLICY",
        }
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "ip6tables-save"

    @override
    def command(self, table: str = "filter") -> StringCommand:
        return StringCommand("ip6tables-save", "-t", QuoteString(table))
