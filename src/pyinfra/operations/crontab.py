from __future__ import annotations

from pyinfra import logger
from pyinfra.api.command import QuoteString, StringCommand
from pyinfra.api.operation import operation
from pyinfra.api.util import try_int
from pyinfra.context import host
from pyinfra.facts.crontab import Crontab, CrontabDict, CrontabFile


def _crontab_entry_line(entry: CrontabDict) -> str:
    if (special_time := entry.get("special_time")) is not None:
        return f"{special_time} {entry['command']}"
    m, h, dom = entry.get("minute"), entry.get("hour"), entry.get("day_of_month")
    mo, dow = entry.get("month"), entry.get("day_of_week")
    sched = " ".join("*" if p is None else str(p) for p in (m, h, dom, mo, dow))
    return f"{sched} {entry['command']}"


def _awk_edit_command(
    temp_filename: str,
    name_comment: str,
    existing_line: str,
    replacement: str | None = None,
    interpolate_variables: bool = False,
) -> StringCommand:
    q_tmp, q_new = QuoteString(temp_filename), QuoteString(f"{temp_filename}.pyinfra-new")
    args: list[str | QuoteString] = [QuoteString(name_comment), QuoteString(existing_line)]
    if replacement is not None:
        escaped = replacement.replace('"', '\\"')
        args.append(f'"{escaped}"' if interpolate_variables else QuoteString(replacement))
    prog = QuoteString(_AWK_REMOVE if replacement is None else _AWK_REPLACE)
    return StringCommand("awk", prog, q_tmp, *args, ">", q_new, "&&", "mv", q_new, q_tmp)


_AWK_NORM = (
    'function nf(x){return (x~/^[0-9]+$/)?(x+0)"":x} '
    r'function nl(v){if(substr(v,1,1)=="@"){if(match(v,/^[^ \t]+[ \t]+/))'
    'return $1" "substr(v,RLENGTH+1);return ""} '
    r"if(match(v,/^[^ \t]+[ \t]+[^ \t]+[ \t]+[^ \t]+[ \t]+[^ \t]+[ \t]+[^ \t]+[ \t]+/))"
    'return nf($1)" "nf($2)" "nf($3)" "nf($4)" "nf($5)" "substr(v,RLENGTH+1);return ""} '
)

_AWK_REMOVE = (
    _AWK_NORM
    + 'BEGIN{c=ARGV[2];l=ARGV[3];ARGV[2]=ARGV[3]="";a=0;n=0} '
    + r'{s=$0;gsub(/^[ \t]+|[ \t]+$/,"",s)} c!=""&&s==c{a=1;b[++n]=$0;next} '
    + 'a&&(s==""||substr(s,1,1)=="#"){b[++n]=$0;next} a{a=0;if(nl(s)==l){'
    + r'for(i=1;i<=n;i++){t=b[i];gsub(/^[ \t]+|[ \t]+$/,"",t);if(t!=c)print b[i]}'
    + "n=0;next}for(i=1;i<=n;i++)print b[i];n=0;print;next} "
    + 'c==""&&s!=""&&substr(s,1,1)!="#"&&nl(s)==l{next} {print} '
    + "END{if(a)for(i=1;i<=n;i++)print b[i]}"
)

_AWK_REPLACE = (
    _AWK_NORM
    + 'BEGIN{c=ARGV[2];l=ARGV[3];r=ARGV[4];ARGV[2]=ARGV[3]=ARGV[4]="";a=0} '
    + r'{s=$0;gsub(/^[ \t]+|[ \t]+$/,"",s)} c!=""&&s==c{a=1;print;next} '
    + 'a&&(s==""||substr(s,1,1)=="#"){print;next} a{a=0;if(nl(s)==l){print r;next}print;next} '
    + 'c==""&&s!=""&&substr(s,1,1)!="#"&&nl(s)==l{print r;next} {print}'
)


@operation()
def crontab(
    command: str,
    present=True,
    user: str | None = None,
    cron_name: str | None = None,
    minute: list[str | int] | str | int | None = None,
    hour: list[str | int] | str | int | None = None,
    month: list[str | int] | str | int | None = None,
    day_of_week: list[str | int] | str | int | None = None,
    day_of_month: list[str | int] | str | int | None = None,
    special_time: str | None = None,
    interpolate_variables=False,
):
    """
    Add/remove/update crontab entries.

    + command: the command for the cron
    + present: whether this cron command should exist
    + user: the user whose crontab to manage
    + cron_name: name the cronjob using a ``# pyinfra-name=<cron_name>`` comment so future
      changes to the command or schedule target that entry, and removal (``present=False``)
      removes both the entry and its name comment
    + minute: which minutes to execute the cron
    + hour: which hours to execute the cron
    + month: which months to execute the cron
    + day_of_week: which day of the week to execute the cron
    + day_of_month: which day of the month to execute the cron
    + special_time: cron "nickname" time (@reboot, @daily, etc), overrides others
    + interpolate_variables: whether to interpolate variables in ``command``

    Cron commands:
        When ``cron_name`` is ``None`` (unnamed entries), entries are matched by their exact
        normalized schedule and command line rather than by command substring. Commands must
        still be unique within a given user's crontab: if duplicate unnamed entries share the
        same command at different schedules, only the first matching entry returned by the
        ``Crontab`` fact is targeted on update or removal. If you require multiple identical
        commands, provide a different ``cron_name`` for each.

        When ``cron_name`` is set (named entries), the name is bound to the crontab entry
        immediately following the ``# pyinfra-name=<cron_name>`` comment line, skipping any
        intervening blank lines or other comments. When removing a named entry
        (``present=False``), both the entry and its ``# pyinfra-name=<cron_name>`` comment
        line are removed while other comments are preserved.

    Cron schedule:
        The values for ``minute``, ``hour``, ``month``, ``day_of_week``,
        ``day_of_month`` can be specified as an integer, a string containing
        a cron schedule or a list of integers or strings. The effective default
        value of all these arguments is "*" when ``special_time`` is not set.

    Special times:
        When provided, ``special_time`` will be used instead of any values passed in
        for ``minute``/``hour``/``month``/``day_of_week``/``day_of_month``.

    **Examples:**

    .. code:: python

        from pyinfra.operations import crontab

        # simple example for a crontab
        crontab.crontab(
            name="Backup /etc weekly",
            command="/bin/tar cf /tmp/etc_bup.tar /etc",
            cron_name="backup_etc",
            day_of_week=0,
            hour=1,
            minute=0,
        )

        # execute every five minutes
        crontab.crontab(
            name="A harmless monitoring example",
            command="/usr/bin/ping 127.0.0.1",
            minute="*/5"
        )

        # execute on reboot
        crontab.crontab(
            name="Create a directory on reboot",
            command="/usr/bin/mkdir /var/run/my_directory",
            special_time="@reboot"
        )
    """

    def comma_sep(value):
        if isinstance(value, (list, tuple)):
            return ",".join(f"{v}" for v in value)
        return value

    minute = comma_sep(minute)
    hour = comma_sep(hour)
    month = comma_sep(month)
    day_of_week = comma_sep(day_of_week)
    day_of_month = comma_sep(day_of_month)

    ctb0: CrontabFile | dict | list[CrontabDict] = host.get_fact(Crontab, user=user)
    # facts from test are in dict or list
    if isinstance(ctb0, dict):
        ctb = CrontabFile(ctb0)
    elif isinstance(ctb0, list):
        ctb = CrontabFile()
        ctb.commands.extend(ctb0)
    else:
        ctb = ctb0
    name_comment = f"# pyinfra-name={cron_name}"

    existing_crontab = ctb.get_command(
        command=command if cron_name is None else None, name=cron_name
    )
    existing_crontab_command = existing_crontab["command"] if existing_crontab else command
    existing_crontab_line = _crontab_entry_line(existing_crontab) if existing_crontab else command

    exists = existing_crontab is not None
    exists_name = existing_crontab is not None and name_comment in existing_crontab.get(
        "comments", ""
    )

    edit_commands: list[str | StringCommand] = []
    temp_filename = host.get_temp_filename()

    if special_time:
        new_crontab_line = f"{special_time} {command}"
    else:
        if minute is None:
            minute = "*"
        if hour is None:
            hour = "*"
        if day_of_month is None:
            day_of_month = "*"
        if month is None:
            month = "*"
        if day_of_week is None:
            day_of_week = "*"
        new_crontab_line = f"{minute} {hour} {day_of_month} {month} {day_of_week} {command}"

    match_name_comment = name_comment if cron_name is not None else ""

    # Don't want the cron and it does exist? Remove the line
    if not present and exists:
        edit_commands.append(
            _awk_edit_command(temp_filename, match_name_comment, existing_crontab_line)
        )

    # Want the cron but it doesn't exist? Append the line
    elif present and not exists:
        logger.debug(f"present: {present}, exists: {exists}")
        if ctb:  # append a blank line if cron entries already exist
            edit_commands.append(f"echo '' >> {temp_filename}")
        if cron_name:
            edit_commands.append(
                StringCommand("echo", QuoteString(name_comment), ">>", temp_filename),
            )

        edit_commands.append(
            StringCommand("echo", QuoteString(new_crontab_line), ">>", temp_filename),
        )

    # We have the cron and it exists, do it's details? If not, replace the line
    elif present and exists:
        assert existing_crontab is not None
        if any(
            (
                exists_name != (cron_name is not None),
                special_time != existing_crontab.get("special_time"),
                try_int(minute) != existing_crontab.get("minute"),
                try_int(hour) != existing_crontab.get("hour"),
                try_int(month) != existing_crontab.get("month"),
                try_int(day_of_week) != existing_crontab.get("day_of_week"),
                try_int(day_of_month) != existing_crontab.get("day_of_month"),
                existing_crontab_command != command,
            ),
        ):
            edit_commands.append(
                _awk_edit_command(
                    temp_filename,
                    match_name_comment,
                    existing_crontab_line,
                    new_crontab_line,
                    interpolate_variables,
                )
            )

    if edit_commands:
        crontab_args: list[str | QuoteString] = []
        if user:
            crontab_args += ["-u", QuoteString(user)]

        # List the crontab into a temporary file if it exists
        if ctb:
            yield StringCommand("crontab -l", *crontab_args, ">", QuoteString(temp_filename))

        # Now yield any edits
        yield from edit_commands

        # Finally, use the tempfile to write a new crontab
        yield StringCommand("crontab", *crontab_args, QuoteString(temp_filename))
    else:
        host.noop(
            f"crontab {command} {'exists' if present else 'does not exist'}",
        )
