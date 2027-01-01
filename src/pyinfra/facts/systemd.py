from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from typing import TypeVar

from typing_extensions import override

from pyinfra.api import FactBase, QuoteString, StringCommand

T = TypeVar("T")

# Valid unit names consist of a "name prefix" and a dot and a suffix specifying the unit type.
# The "unit prefix" must consist of one or more valid characters
# (ASCII letters, digits, ":", "-", "_", ".", and "\").
# The total length of the unit name including the suffix must not exceed 256 characters.
# The type suffix must be one of
# ".service", ".socket", ".device", ".mount", ".automount",
# ".swap", ".target", ".path", ".timer", ".slice", or ".scope".
# Units names can be parameterized by a single argument called the "instance name".
# A template unit must have a single "@" at the end of the name (right before the type suffix).
# The name of the full unit is formed by inserting the instance name
# between "@" and the unit type suffix.
SYSTEMD_UNIT_NAME_REGEX = (
    r"[a-zA-Z0-9\:\-\_\.\\\@]+\."
    r"(?:service|socket|device|mount|automount|swap|target|path|timer|slice|scope)"
)


def _make_systemctl_cmd(
    user_mode: bool = False, machine: str | None = None, user_name: str | None = None
) -> StringCommand:
    # base command for normal and user mode
    systemctl_cmd: list[str | QuoteString] = ["systemctl --user" if user_mode else "systemctl"]

    # add user and machine flag if given in args
    if machine is not None:
        if user_name is not None:
            systemctl_cmd.append(QuoteString(f"--machine={user_name}@{machine}"))
        else:
            systemctl_cmd.append(QuoteString(f"--machine={machine}"))
    elif user_name is not None:
        # If only the user is given, assume that the connection should be made to the local machine
        systemctl_cmd.append(QuoteString(f"--machine={user_name}@.host"))

    return StringCommand(*systemctl_cmd)


class SystemdUnitPropertyFactBase(FactBase[T]):
    """
    Base for facts reading ``systemctl show`` properties of each unit.
    """

    abstract = True

    state_key: str

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "systemctl"

    def get_properties(self) -> list[str]:
        return [self.state_key]

    @override
    def command(
        self,
        user_mode: bool = False,
        machine: str | None = None,
        user_name: str | None = None,
        services: str | list[str] | None = None,
    ) -> StringCommand:
        fact_cmd = _make_systemctl_cmd(
            user_mode=user_mode,
            machine=machine,
            user_name=user_name,
        )

        if services is None:
            service_strs = [QuoteString("*")]
        elif isinstance(services, str):
            service_strs = [QuoteString(services)]
        elif isinstance(services, Iterable):
            service_strs = [QuoteString(s) for s in services]

        property_args: list[str] = []
        for name in ["Id", *self.get_properties()]:
            property_args.extend(["--property", name])

        cmd = StringCommand(fact_cmd, "show", "--all", *property_args, *service_strs)

        if user_mode:
            # In the planning stage, user managers might not be available yet. We
            # swallow the error `Failed to connect to user scope bus ...`, so that the
            # preparation stage does not fail.
            return StringCommand("(", cmd, "2>/dev/null", "||", "true", ")")

        return cmd

    def iter_unit_properties(self, output: list[str]) -> Iterator[tuple[str, str, str]]:
        """
        Yields ``(unit, property, value)`` for each of the fact's properties.
        """
        properties = self.get_properties()
        current_unit = None
        for line in output:
            line = line.strip()

            try:
                key, value = line.split("=", 1)
            except ValueError:
                current_unit = None  # reset current_unit just in case
                continue

            if key == "Id" and re.match(SYSTEMD_UNIT_NAME_REGEX, value):
                current_unit = value
                continue

            if key in properties and current_unit:
                yield current_unit, key, value


class SystemdStatus(SystemdUnitPropertyFactBase[dict[str, bool]]):
    """
    Returns a dictionary map of systemd units to booleans indicating whether they are active.

    + user_mode: whether to use user mode
    + machine: machine name

    .. code:: python

        {
            "ssh.service": True,
            "containerd.service": True,
            "apt-daily.timer": False,
        }
    """

    default = dict

    state_key = "SubState"
    state_values = ["running", "waiting", "exited", "listening", "mounted", "active", "plugged"]

    @override
    def process(self, output: list[str]) -> dict[str, bool]:
        return {
            unit: value in self.state_values for unit, _, value in self.iter_unit_properties(output)
        }


class SystemdEnabled(SystemdStatus):
    """
    Returns a dictionary map of systemd units to booleans indicating whether they are enabled.

    .. code:: python

        {
            "ssh.service": True,
            "containerd.service": True,
            "apt-daily.timer": False,
        }
    """

    state_key = "UnitFileState"
    # ``alias`` units are another name for an enabled unit: ``systemctl is-enabled`` exits 0
    # for them and ``systemctl enable`` refuses to operate on them. These stay ``False``:
    # - ``linked`` and ``linked-runtime`` are not enabled yet, ``systemctl enable`` enables them
    # - ``enabled-runtime`` is lost on reboot, ``systemctl enable`` makes it persistent
    # - ``bad`` and ``transient`` units cannot be enabled, so the ``systemctl`` error shows
    # - ``indirect`` does not say whether the ``Also=`` units are enabled
    # Masked units are handled separately by ``SystemdMasked``.
    state_values = ["enabled", "static", "generated", "alias"]


class SystemdMasked(SystemdUnitPropertyFactBase[dict[str, str | None]]):
    """
    Returns a dictionary map of systemd units to how they are masked: ``"masked"``
    (persistently, until unmasked), ``"masked-runtime"`` (until the next reboot) or
    ``None`` when not masked.

    .. code:: python

        {
            "ssh.service": None,
            "x11-common.service": "masked",
            "cups.service": "masked-runtime",
        }
    """

    default = dict

    state_key = "UnitFileState"
    state_values = ["masked", "masked-runtime"]

    @override
    def process(self, output: list[str]) -> dict[str, str | None]:
        return {
            unit: value if value in self.state_values else None
            for unit, _, value in self.iter_unit_properties(output)
        }


class SystemdWantedBy(SystemdUnitPropertyFactBase[dict[str, list[str]]]):
    """
    Returns a dictionary map of systemd units to the units that pull them in (``WantedBy``,
    ``RequiredBy`` and ``UpheldBy``). Unlike ``SystemdEnabled`` this also shows whether a
    masked unit is still enabled, as masking keeps the links that enabling created.

    .. code:: python

        {
            "ssh.service": ["multi-user.target"],
            "cups.service": [],
        }
    """

    default = dict

    @override
    def get_properties(self) -> list[str]:
        return ["WantedBy", "RequiredBy", "UpheldBy"]

    @override
    def process(self, output: list[str]) -> dict[str, list[str]]:
        units: dict[str, list[str]] = {}
        for unit, _, value in self.iter_unit_properties(output):
            units.setdefault(unit, []).extend(value.split())
        return units
