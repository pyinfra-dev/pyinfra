"""
Manage NixOS systems: rebuild the configuration, roll back and clean old
generations. See https://nixos.org/
"""

from __future__ import annotations

import re

from pyinfra.api import OperationError, QuoteString, StringCommand, operation
from pyinfra.facts.nixos import NIXOS_SYSTEM_PROFILE

REBUILD_ACTIONS = ("switch", "boot", "test", "build", "dry-build", "dry-activate")
ROLLBACK_ACTIONS = ("switch", "boot", "test")

# ``nix-env --delete-generations`` reads a bare number as a generation number
# and ``old`` as every old generation, so only accept a ``<days>d`` period.
_OLDER_THAN_RE = re.compile(r"[0-9]+d")


@operation(is_idempotent=False)
def rebuild(
    action: str = "switch",
    flake: str | None = None,
    upgrade: bool = False,
):
    """
    Build the NixOS configuration and apply it with ``nixos-rebuild``.

    + action: one of ``switch``, ``boot``, ``test``, ``build``, ``dry-build`` or ``dry-activate``
    + flake: flake ref of the configuration, ie ``/etc/nixos#myhost``
    + upgrade: update the root user's channels first (``--upgrade``)

    This always runs. Gate it on a change to the configuration with ``_if``.

    **Example:**

    .. code:: python

        from pyinfra.operations import files, nixos
        config = files.put(
            name="Upload the NixOS configuration",
            src="nixos/configuration.nix",
            dest="/etc/nixos/configuration.nix",
        )

        nixos.rebuild(
            name="Apply the NixOS configuration",
            _if=config.did_change,
        )
    """

    if action not in REBUILD_ACTIONS:
        raise OperationError(
            f"invalid action: {action}, must be one of {', '.join(REBUILD_ACTIONS)}"
        )

    command: list[str | QuoteString] = ["nixos-rebuild", action]
    if upgrade:
        command.append("--upgrade")
    if flake is not None:
        command += ["--flake", QuoteString(flake)]

    yield StringCommand(*command)


@operation(is_idempotent=False)
def rollback(action: str = "switch"):
    """
    Roll back the NixOS system to the previous generation.

    + action: one of ``switch``, ``boot`` or ``test``

    **Example:**

    .. code:: python

        from pyinfra.operations import nixos
        nixos.rollback(
            name="Roll back to the previous NixOS generation",
        )
    """

    if action not in ROLLBACK_ACTIONS:
        raise OperationError(
            f"invalid action: {action}, must be one of {', '.join(ROLLBACK_ACTIONS)}"
        )

    yield f"nixos-rebuild {action} --rollback"


@operation(is_idempotent=False)
def delete_generations(
    older_than: str | None = None,
    keep: int | None = None,
):
    """
    Delete old generations of the NixOS system profile. Run ``nix.gc`` afterwards
    to free the store, and ``nixos.rebuild`` with ``action="boot"`` to drop the
    boot entries.

    + older_than: delete generations older than this number of days, ie ``30d``
    + keep: keep only this number of the latest generations

    **Example:**

    .. code:: python

        from pyinfra.operations import nixos
        nixos.delete_generations(
            name="Keep the last 5 NixOS generations",
            keep=5,
        )
    """

    if (older_than is None) == (keep is None):
        raise OperationError("exactly one of older_than or keep is required")

    if keep is not None:
        if keep < 1:
            raise OperationError("keep must be 1 or more")
        spec = f"+{keep}"
    elif older_than is not None and _OLDER_THAN_RE.fullmatch(older_than):
        spec = older_than
    else:
        raise OperationError(f"invalid older_than: {older_than}, must be a number of days, ie 30d")

    yield StringCommand(
        "nix-env --delete-generations -p",
        NIXOS_SYSTEM_PROFILE,
        QuoteString(spec),
    )
