"""
Manage launchd services.
"""

from __future__ import annotations

from pyinfra import host
from pyinfra.api import QuoteString, operation
from pyinfra.api.command import make_formatted_string_command
from pyinfra.facts.launchd import LaunchdStatus

from .util.service import handle_service_control


@operation()
def service(
    service: str,
    running=True,
    restarted=False,
    command: str | None = None,
):
    """
    Manage the state of launchd managed services.

    + service: name of the service to manage
    + running: whether the service should be running
    + restarted: whether the service should be restarted
    + command: custom command to pass like: ``launchctl <command> <service>``
    """

    was_running = host.get_fact(LaunchdStatus).get(service, None)

    yield from handle_service_control(
        host,
        service,
        host.get_fact(LaunchdStatus),
        "launchctl {1} {0}",
        running,
        # No support for restart/reload
        command=command,
    )

    # No restart command, so just stop/start
    if restarted and was_running:
        yield make_formatted_string_command("launchctl stop {0}", QuoteString(service))
        yield make_formatted_string_command("launchctl start {0}", QuoteString(service))
