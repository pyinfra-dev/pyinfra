"""
The files facts provide information about the filesystem and it's contents on the target host.

Facts need to be imported before use, eg

.. code:: python

    from pyinfra.facts.files import File
"""

from __future__ import annotations

import re
import stat
from datetime import datetime, UTC
from typing import TYPE_CHECKING, Literal, NotRequired

from typing_extensions import TypedDict, override

from pyinfra.api import StringCommand
from pyinfra.api.command import QuoteString, make_formatted_string_command
from pyinfra.api.facts import FactBase
from pyinfra.api.util import try_int
from pyinfra.facts.util.units import parse_size

LINUX_STAT_COMMAND = (
    "stat -c 'user=%U group=%G mode=%A atime=%X mtime=%Y ctime=%Z size=%s uid=%u gid=%g %N'"
)
BSD_STAT_COMMAND = (
    "stat -f 'user=%Su group=%Sg mode=%Sp atime=%a mtime=%m ctime=%c size=%z uid=%u gid=%g %N%SY'"
)
# Match the UTC timestamps returned by both stat commands.
LS_COMMAND = "TZ=UTC0 ls -ld"
LS_ID_COMMAND = "ls -ldn"

STAT_REGEX = (
    r"user=(.*) group=(.*) mode=(.*) "
    r"atime=(-?[0-9]*) mtime=(-?[0-9]*) ctime=(-?[0-9]*) "
    r"size=([0-9]*) uid=([0-9]+) gid=([0-9]+) (.*)"
)

# ls -ld output: permissions links user group size month day year/time path
# Supports attribute markers: . (SELinux), @ (extended attrs), + (ACL)
# Handles both "MMM DD" and "DD MMM" date formats
LS_REGEX = (
    r"^([dlbcsp-][-rwxstST]{9}[.@+]?)\s+\d+\s+(\S+)\s+(\S+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(.+)$"
)

FLAG_TO_TYPE = {
    "b": "block",
    "c": "character",
    "d": "directory",
    "l": "link",
    "s": "socket",
    "p": "fifo",
    "-": "file",
}

# Each item is a map of character to permission octal to be combined, taken from stdlib:
# https://github.com/python/cpython/blob/c1c3be0f9dc414bfae9a5718451ca217751ac687/Lib/stat.py#L128-L154
CHAR_TO_PERMISSION = (
    # User
    {"r": stat.S_IRUSR},
    {"w": stat.S_IWUSR},
    {"x": stat.S_IXUSR, "S": stat.S_ISUID, "s": stat.S_IXUSR | stat.S_ISUID},
    # Group
    {"r": stat.S_IRGRP},
    {"w": stat.S_IWGRP},
    {"x": stat.S_IXGRP, "S": stat.S_ISGID, "s": stat.S_IXGRP | stat.S_ISGID},
    # Other
    {"r": stat.S_IROTH},
    {"w": stat.S_IWOTH},
    {"x": stat.S_IXOTH, "T": stat.S_ISVTX, "t": stat.S_IXOTH | stat.S_ISVTX},
)


def _unquote_stat_name(name: str) -> str:
    """
    Strip the quoting `stat %N` (or `ls -ld`) wraps a path in:
    'name' (GNU coreutils), `name' (older GNU/RHEL 6), or "name" (uutils-coreutils).
    """
    for opener, closer in (("'", "'"), ("`", "'"), ('"', '"')):
        if (
            len(name) >= len(opener) + len(closer)
            and name.startswith(opener)
            and name.endswith(closer)
        ):
            return name[len(opener) : -len(closer)]
    return name


def _parse_mode(mode: str) -> int:
    """
    Converts ls mode output (rwxrwxrwx) -> octal permission integer (755).
    """

    out = 0

    for i, char in enumerate(mode):
        for c, m in CHAR_TO_PERMISSION[i].items():
            if char == c:
                out |= m
                break

    return int(oct(out)[2:])


def _parse_datetime(value: str) -> datetime | None:
    value = try_int(value)
    if isinstance(value, int):
        return datetime.fromtimestamp(value, UTC).replace(tzinfo=None)
    return None


def _parse_ls_timestamp(month: str, day: str, year_or_time: str) -> datetime | None:
    """
    Parse ls timestamp format.
    Examples: "Jan  1  1970", "Apr  2  2025", "Dec 31 12:34"
    """
    try:
        # Month abbreviation to number mapping
        month_map = {
            "Jan": 1,
            "Feb": 2,
            "Mar": 3,
            "Apr": 4,
            "May": 5,
            "Jun": 6,
            "Jul": 7,
            "Aug": 8,
            "Sep": 9,
            "Oct": 10,
            "Nov": 11,
            "Dec": 12,
        }

        month_num = month_map.get(month)
        if month_num is None:
            return None

        day_num = int(day)

        # Check if year_or_time is a year (4 digits) or time (HH:MM)
        if ":" in year_or_time:
            # It's a time, assume current year
            import time

            current_year = time.gmtime().tm_year
            hour, minute = map(int, year_or_time.split(":"))
            return datetime(current_year, month_num, day_num, hour, minute)
        else:
            # It's a year
            year_num = int(year_or_time)
            return datetime(year_num, month_num, day_num)

    except (ValueError, TypeError):
        return None


def _parse_ls_output(output: str) -> tuple[FileDict, str] | None:
    """
    Parse ls -ld output and extract file information.
    Example: drwxr-xr-x    1 root     root           416 Jan  1  1970 /
    """
    match = re.match(LS_REGEX, output.strip())
    if not match:
        return None

    permissions = match.group(1)
    user = match.group(2)
    group = match.group(3)
    size = match.group(4)
    date_part1 = match.group(5)
    date_part2 = match.group(6)
    year_or_time = match.group(7)
    path = match.group(8)

    # Determine if it's "MMM DD" or "DD MMM" format
    if date_part1.isdigit():
        # "DD MMM" format (e.g., "22 Jun")
        day = date_part1
        month = date_part2
    else:
        # "MMM DD" format (e.g., "Jun 22")
        month = date_part1
        day = date_part2

    # Extract file type from first character of permissions
    path_type = FLAG_TO_TYPE[permissions[0]]

    # Parse mode (skip first character which is file type, and any trailing attribute markers)
    # Remove trailing attribute markers (.@+) if present
    mode_str = permissions[1:10]  # Take exactly 9 characters after file type
    mode = _parse_mode(mode_str)

    # Parse timestamp - ls shows modification time
    mtime = _parse_ls_timestamp(month, day, year_or_time)

    data: FileDict = {
        "user": user,
        "group": group,
        "mode": mode,
        "atime": None,  # ls doesn't provide atime
        "mtime": mtime,
        "ctime": None,  # ls doesn't provide ctime
        "size": try_int(size),
    }

    # Handle symbolic links
    if path_type == "link" and " -> " in path:
        filename, target = path.split(" -> ", 1)
        data["link_target"] = _unquote_stat_name(target)

    return data, path_type


class FileDict(TypedDict):
    mode: int
    size: int | str
    atime: datetime | None
    mtime: datetime | None
    ctime: datetime | None
    user: str
    group: str
    uid: NotRequired[int]
    gid: NotRequired[int]
    link_target: NotRequired[str]


class File(FactBase[FileDict | Literal[False] | None]):
    """
    Returns information about a file on the remote system:

    .. code:: python

        {
            "user": "pyinfra",
            "group": "pyinfra",
            "uid": 1000,
            "gid": 1000,
            "mode": 644,
            "size": 3928,
        }

    If the path does not exist:
        returns ``None``

    If the path exists but is not a file:
        returns ``False``
    """

    type = "file"

    @override
    def command(self, path):
        if path.startswith("~/"):
            # Do not quote leading tilde to ensure that it gets properly expanded by the shell
            path = StringCommand("~/", QuoteString(path[2:]), _separator="")
        else:
            path = QuoteString(path)

        return make_formatted_string_command(
            (
                # only stat if the path exists (file or symlink)
                "! {{ test -e {0} || test -L {0}; }} || "
                "{{ {linux_stat_command} {0} 2> /dev/null || "
                "{bsd_stat_command} {0} || "
                "{{ {ls_command} {0} && {ls_id_command} {0}; }}; }}"
            ),
            path,
            linux_stat_command=LINUX_STAT_COMMAND,
            bsd_stat_command=BSD_STAT_COMMAND,
            ls_command=LS_COMMAND,
            ls_id_command=LS_ID_COMMAND,
        )

    @override
    def process(self, output) -> FileDict | Literal[False] | None:
        # Try to parse as stat output first
        match = re.match(STAT_REGEX, output[0])
        if match:
            mode = match.group(3)
            path_type = FLAG_TO_TYPE[mode[0]]

            data: FileDict = {
                "user": match.group(1),
                "group": match.group(2),
                "uid": int(match.group(8)),
                "gid": int(match.group(9)),
                "mode": _parse_mode(mode[1:]),
                "atime": _parse_datetime(match.group(4)),
                "mtime": _parse_datetime(match.group(5)),
                "ctime": _parse_datetime(match.group(6)),
                "size": try_int(match.group(7)),
            }

            if path_type != self.type:
                return False

            if path_type == "link":
                filename = match.group(10)
                filename, target = filename.split(" -> ")
                data["link_target"] = _unquote_stat_name(target)

            return data

        # Try to parse as ls output
        ls_result = _parse_ls_output(output[0])
        if ls_result is not None:
            data, path_type = ls_result

            if path_type != self.type:
                return False

            if len(output) > 1:
                numeric_ls_result = _parse_ls_output(output[1])
                if numeric_ls_result is not None:
                    numeric_data, _ = numeric_ls_result
                    numeric_user = numeric_data["user"]
                    numeric_group = numeric_data["group"]
                    if numeric_user.isdigit() and numeric_group.isdigit():
                        data["uid"] = int(numeric_user)
                        data["gid"] = int(numeric_group)

            return data

        return None


class Link(File):
    """
    Returns information about a link on the remote system:

    .. code:: python

        {
            "user": "pyinfra",
            "group": "pyinfra",
            "uid": 1000,
            "gid": 1000,
            "link_target": "/path/to/link/target"
        }

    If the path does not exist:
        returns ``None``

    If the path exists but is not a link:
        returns ``False``
    """

    type = "link"


class Directory(File):
    """
    Returns information about a directory on the remote system:

    .. code:: python

        {
            "user": "pyinfra",
            "group": "pyinfra",
            "uid": 1000,
            "gid": 1000,
            "mode": 644,
        }

    If the path does not exist:
        returns ``None``

    If the path exists but is not a directory:
        returns ``False``
    """

    type = "directory"


class Socket(File):
    """
    Returns information about a socket on the remote system:

    .. code:: python

        {
            "user": "pyinfra",
            "group": "pyinfra",
            "uid": 1000,
            "gid": 1000,
        }

    If the path does not exist:
        returns ``None``

    If the path exists but is not a socket:
        returns ``False``
    """

    type = "socket"


class SameFile(FactBase[bool]):
    """
    Returns ``True`` if ``path`` and ``target`` refer to the same file (same device and
    inode, ie one is a hard link to the other), otherwise ``False``.
    """

    @override
    def command(self, path: str, target: str) -> StringCommand:
        return make_formatted_string_command(
            "test {0} -ef {1} && echo true || echo false",
            QuoteString(path),
            QuoteString(target),
        )

    @override
    def process(self, output: list[str]) -> bool:
        return output == ["true"]


if TYPE_CHECKING:
    FactBaseOptionalStr = FactBase[str | None]
else:
    FactBaseOptionalStr = FactBase


class HashFileFactBase(FactBaseOptionalStr):
    _raw_cmd: str
    _regexes: tuple[str, str]

    @override
    def __init_subclass__(cls, digits: int, cmds: list[str], **kwargs) -> None:
        super().__init_subclass__(**kwargs)

        # Read files through stdin so checksum tools never see the filename,
        # avoiding GNU coreutils' backslash/newline escaping (see #1911).
        raw_hash_cmds = [f"{cmd} < {{0}} 2> /dev/null" for cmd in cmds]
        raw_hash_cmd = " || ".join(raw_hash_cmds)
        cls._raw_cmd = f"test -e {{0}} && ( {raw_hash_cmd} ) || true"

        cls._regexes = (
            # GNU coreutils / shasum stdin style: "<hash>  -"
            r"^([a-fA-F0-9]{%d})\s+-\s*$" % digits,  # noqa: UP031
            # BSD digest stdin style: just "<hash>"
            r"^([a-fA-F0-9]{%d})$" % digits,  # noqa: UP031
        )

    @override
    def command(self, path):
        return make_formatted_string_command(self._raw_cmd, QuoteString(path))

    @override
    def process(self, output) -> str | None:
        output = output[0]
        for regex in self._regexes:
            matches = re.match(regex, output)
            if matches:
                return matches.group(1)
        return None


class Sha1File(HashFileFactBase, digits=40, cmds=["sha1sum", "shasum", "sha1"]):
    """
    Returns a SHA1 hash of a file. Works with both sha1sum and sha1. Returns
    ``None`` if the file does not exist.
    """


class Sha256File(HashFileFactBase, digits=64, cmds=["sha256sum", "shasum -a 256", "sha256"]):
    """
    Returns a SHA256 hash of a file, or ``None`` if the file does not exist.
    """


class Sha384File(HashFileFactBase, digits=96, cmds=["sha384sum", "shasum -a 384", "sha384"]):
    """
    Returns a SHA384 hash of a file, or ``None`` if the file does not exist.
    """


class Md5File(HashFileFactBase, digits=32, cmds=["md5sum", "md5"]):
    """
    Returns an MD5 hash of a file, or ``None`` if the file does not exist.
    """


class FindInFile(FactBase):
    """
    Checks for the existence of text in a file using grep. Returns a list of matching
    lines if the file exists, and ``None`` if the file does not.
    """

    @override
    def command(self, path, pattern, interpolate_variables=False, extended_regex=False):
        self.exists_flag = f"__pyinfra_exists_{path}"

        if interpolate_variables:
            pattern = '"{}"'.format(pattern.replace('"', '\\"'))
        else:
            pattern = QuoteString(pattern)

        return make_formatted_string_command(
            ("{3} -e {0} {1} 2> /dev/null || ( find {1} -type f > /dev/null && echo {2} || true )"),
            pattern,
            QuoteString(path),
            QuoteString(self.exists_flag),
            "grep -E" if extended_regex else "grep",
        )

    @override
    def process(self, output):
        # If output is the special string: no matches, so return an empty list;
        # this allows us to differentiate between no matches in an existing file
        # or a file not existing.
        if output and output[0] == self.exists_flag:
            return []

        return output


class FindFilesBase(FactBase):
    abstract = True
    default = list
    type_flag: str

    @override
    def process(self, output):
        return output

    @override
    def command(
        self,
        path: str,
        size: str | int | None = None,
        min_size: str | int | None = None,
        max_size: str | int | None = None,
        maxdepth: int | None = None,
        fname: str | None = None,
        iname: str | None = None,
        regex: str | None = None,
        path_match: str | None = None,
        args: list[str] | None = None,
        quote_path=True,
    ):
        """
        @param path: the path to start the search from
        @param size: exact size in bytes or human-readable format.
                     GB means 1e9 bytes, GiB means 2^30 bytes
        @param min_size: minimum size in bytes or human-readable format
        @param max_size: maximum size in bytes or human-readable format
        @param maxdepth: maximum depth to descend to
        @param name: True if the last component of the pathname being examined matches pattern.
                      Special shell pattern matching characters (“[”, “]”, “*”, and “?”)
                      may be used as part of pattern.
                      These characters may be matched explicitly
                      by escaping them with a backslash (“\\”).

        @param iname: Like -name, but the match is case insensitive.
        @param regex: True if the whole path of the file matches pattern using regular expression.
        @param path_match: glob matched against the whole path via ``-path``. The pattern is
                           always shell-quoted so the shell passes it literally and find itself
                           does the globbing, which keeps glob matching without an unquoted path.
        @param args: additional arguments to pass to find
        @param quote_path: if the path should be quoted
        @return:
        """
        if args is None:
            args = []

        def maybe_quote(value):
            return QuoteString(value) if quote_path else value

        command = [
            "find",
            maybe_quote(path),
            "-type",
            self.type_flag,
        ]

        """
        Why we need special handling for size:
        https://unix.stackexchange.com/questions/275925/why-does-find-size-1g-not-find-any-files
        In short, 'c' means bytes, without it, it means 512-byte blocks.
        If we use any units other than 'c', it has a weird rounding behavior,
        and is implementation-specific. So, we always use 'c'
        """
        if "-size" not in args:
            if min_size is not None:
                command.append("-size")
                command.append(f"+{parse_size(min_size)}c")

            if max_size is not None:
                command.append("-size")
                command.append(f"-{parse_size(max_size)}c")

            if size is not None:
                command.append("-size")
                command.append(f"{parse_size(size)}c")

        if maxdepth is not None and "-maxdepth" not in args:
            command.append("-maxdepth")
            command.append(f"{maxdepth}")

        if fname is not None and "-fname" not in args:
            command.append("-name")
            command.append(maybe_quote(fname))

        if iname is not None and "-iname" not in args:
            command.append("-iname")
            command.append(maybe_quote(iname))

        if regex is not None and "-regex" not in args:
            command.append("-regex")
            command.append(maybe_quote(regex))

        if path_match is not None and "-path" not in args:
            command.append("-path")
            command.append(QuoteString(path_match))

        command.extend(args)

        command.append("||")
        command.append("true")

        return StringCommand(*command)


class FindFiles(FindFilesBase):
    """
    Returns a list of files from a start path, recursively using ``find``.
    """

    type_flag = "f"


class FindLinks(FindFilesBase):
    """
    Returns a list of links from a start path, recursively using ``find``.
    """

    type_flag = "l"


class FindDirectories(FindFilesBase):
    """
    Returns a list of directories from a start path, recursively using ``find``.
    """

    type_flag = "d"


class Flags(FactBase):
    """
    Returns a list of the file flags set for the specified file or directory.
    """

    @override
    def requires_command(self, path) -> str:
        return "chflags"  # don't try to retrieve them if we can't set them

    @override
    def command(self, path):
        return make_formatted_string_command(
            "! test -e {0} || stat -f %Sf {0}",
            QuoteString(path),
        )

    @override
    def process(self, output):
        return [flag for flag in output[0].split(",") if len(flag) > 0] if len(output) == 1 else []


MARKER_DEFAULT = "# {mark} PYINFRA BLOCK"
MARKER_BEGIN_DEFAULT = "BEGIN"
MARKER_END_DEFAULT = "END"
EXISTS = "__pyinfra_exists_"
MISSING = "__pyinfra_missing_"


class Block(FactBase):
    """
    Returns a (possibly empty) list of the lines found between the markers.

    .. code:: python

        [
            "xray: one",
            "alpha: two"
        ]

    If the ``path`` doesn't exist
        returns ``None``

    If the ``path`` exists but the markers are not found
        returns ``[]``
    """

    # if markers aren't found, awk will return 0 and produce no output but we need to
    # distinguish between "markers not found" and "markers found but nothing between them"
    # for the former we use the empty list (created the call to default) and for the latter
    # the list with a single empty string.
    default = list

    @override
    def command(self, path, marker=None, begin=None, end=None):
        self.path = path
        start = (marker or MARKER_DEFAULT).format(mark=begin or MARKER_BEGIN_DEFAULT)
        end = (marker or MARKER_DEFAULT).format(mark=end or MARKER_END_DEFAULT)
        if start == end:
            raise ValueError(f"delimiters for block must be different but found only '{start}'")

        backstop = make_formatted_string_command(
            "(find {0} -type f > /dev/null && echo {1} || echo {2} )",
            QuoteString(path),
            QuoteString(f"{EXISTS}{path}"),
            QuoteString(f"{MISSING}{path}"),
        )

        # markers are passed as arguments and matched literally (not as regexes) so that
        # characters like ``/`` or ``'`` in them can't break the awk program
        cmd = StringCommand(
            'awk \'BEGIN {s=ARGV[2]; e=ARGV[3]; ARGV[2]=ARGV[3]=""} '
            "index($0, e) {f=0} f; index($0, s) {f=1}' ",
            QuoteString(path),
            " ",
            QuoteString(start),
            " ",
            QuoteString(end),
            " || ",
            backstop,
            _separator="",
        )
        return cmd

    @override
    def process(self, output):
        if output and (output[0] == f"{EXISTS}{self.path}"):
            return []
        if output and (output[0] == f"{MISSING}{self.path}"):
            return None
        return output


class FileContents(FactBase[list[str] | None]):
    """
    Returns the contents of a file as a list of lines, or ``None`` if the file does not exist.
    """

    @override
    def command(self, path):
        self.missing_flag = f"{MISSING}{path}"
        return make_formatted_string_command(
            "( test -e {0} && cat {0} ) || echo {1}",
            QuoteString(path),
            QuoteString(self.missing_flag),
        )

    @override
    def process(self, output) -> list[str] | None:
        # If output is the missing flag, the file doesn't exist
        if output and output[0] == self.missing_flag:
            return None
        return output
