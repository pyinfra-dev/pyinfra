from __future__ import annotations

import re
from collections import defaultdict

from typing_extensions import override

from pyinfra.api import FactBase, HiddenValue, QuoteString, StringCommand
from pyinfra.api.util import try_int

from .util.databases import parse_columns_and_rows


def make_mysql_command(
    database: str | None = None,
    user: str | None = None,
    password: str | None = None,
    host: str | None = None,
    port: int | None = None,
    executable="mysql",
):
    target_bits: list[str | StringCommand] = [executable]

    if database:
        target_bits.append(StringCommand(QuoteString(database)))

    if user:
        # Quote the username as it may contain special characters
        target_bits.append(StringCommand("-u", QuoteString(user), _separator=""))

    if password:
        # Quote the password as it may contain special characters
        target_bits.append(StringCommand("-p", QuoteString(HiddenValue(password)), _separator=""))

    if host:
        target_bits.append(StringCommand("-h", QuoteString(host), _separator=""))

    if port:
        target_bits.append(StringCommand("-P", QuoteString(str(port)), _separator=""))

    return StringCommand(*target_bits)


def make_execute_mysql_command(
    command: str | StringCommand,
    ignore_errors=False,
    **mysql_kwargs,
):
    commands_bits = [
        make_mysql_command(**mysql_kwargs),
        "-Be",
        QuoteString(command),  # quote this whole item as a single shell argument
    ]

    if ignore_errors:
        commands_bits.extend(["||", "true"])

    return StringCommand(*commands_bits)


class MysqlFactBase(FactBase):
    abstract = True

    mysql_command: str
    ignore_errors = False

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "mysql"

    @override
    def command(
        self,
        # Details for speaking to MySQL via `mysql` CLI via `mysql` CLI
        mysql_user=None,
        mysql_password=None,
        mysql_host=None,
        mysql_port=None,
    ) -> StringCommand:
        return make_execute_mysql_command(
            self.mysql_command,
            ignore_errors=self.ignore_errors,
            user=mysql_user,
            password=mysql_password,
            host=mysql_host,
            port=mysql_port,
        )


class MysqlDatabases(MysqlFactBase):
    """
    Returns a dict of existing MySQL databases and associated data:

    .. code:: python

        {
            "mysql": {
                "character_set": "latin1",
                "collation_name": "latin1_swedish_ci"
            },
        }
    """

    default = dict
    mysql_command = "SELECT * FROM information_schema.SCHEMATA"

    @override
    def process(self, output):
        rows = parse_columns_and_rows(
            output,
            "\t",
            title_parser=lambda title: title.lower(),
        )

        databases = {}

        for details in rows:
            databases[details.pop("schema_name")] = {
                "character_set": details["default_character_set_name"],
                "collation_name": details["default_collation_name"],
            }

        return databases


class MysqlUsers(MysqlFactBase):
    """
    Returns a dict of MySQL ``user@host``'s and their associated data:

    .. code:: python

        {
            "user@host": {
                "privileges": ["Alter", "Grant"],
                'max_connections': 5,
                ...
            },
        }
    """

    default = dict
    mysql_command = "SELECT * FROM mysql.user"

    @override
    def process(self, output):
        rows = parse_columns_and_rows(output, "\t")

        users = {}

        for details in rows:
            if details.get("Host") is None or details.get("User") is None:
                continue  # pragma: no cover

            privileges = []

            for key, value in list(details.items()):
                if key.endswith("_priv") and details.pop(key) == "Y":
                    privileges.append(key.replace("_priv", ""))

                if key.startswith("max_"):
                    details[key] = try_int(value)

                if key in ("password_expired", "is_role"):
                    details[key] = value == "Y"

            details["privileges"] = sorted(privileges)

            # Attach the user in the format user@host
            users[f"{details.pop('User')}@{details.pop('Host')}"] = details

        return users


# A quoted name can hold any character, a backtick is written twice
_QUOTED_NAME = r"`(?:[^`]|``)+`"

MYSQL_GRANT_REGEX = (
    rf"^GRANT ([A-Z,\s]+) ON ((?:\*|{_QUOTED_NAME})\.(?:\*|{_QUOTED_NAME})) "
    rf"TO {_QUOTED_NAME}@{_QUOTED_NAME}(.*)"
)


class MysqlUserGrants(MysqlFactBase):
    """
    Returns a dict of ``<database>`.<table>`` with a set of granted privileges for each:

    .. code:: python

        {
            "`pyinfra_stuff`.*": {
                "SELECT",
                "INSERT",
                "GRANT OPTION",
            },
        }
    """

    default = dict
    # Ignore errors as SHOW GRANTS will error if the user does not exist
    ignore_errors = True

    @override
    def command(  # type: ignore[override]
        self,
        user,
        hostname="localhost",
        # Details for speaking to MySQL via `mysql` CLI via `mysql` CLI
        mysql_user=None,
        mysql_password=None,
        mysql_host=None,
        mysql_port=None,
    ) -> StringCommand:
        self.mysql_command = f'SHOW GRANTS FOR "{user}"@"{hostname}"'

        return super().command(
            mysql_user,
            mysql_password,
            mysql_host,
            mysql_port,
        )

    @override
    def process(self, output):
        database_table_privileges = defaultdict(set)

        for line in output:
            matches = re.match(MYSQL_GRANT_REGEX, line)
            if not matches:
                continue

            privileges, database_table, extras = matches.groups()

            # MySQL outputs this pre-escaped
            database_table = database_table.replace("\\\\", "\\")

            for privilege in privileges.split(","):
                privilege = privilege.strip()
                database_table_privileges[database_table].add(privilege)

            if "WITH GRANT OPTION" in extras:
                database_table_privileges[database_table].add("GRANT OPTION")

        return database_table_privileges
