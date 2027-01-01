"""
The files operations handles filesystem state, file uploads and template generation.
"""

from __future__ import annotations

import os
import posixpath
import re
import sys
import traceback
from datetime import datetime, timedelta, UTC
from fnmatch import fnmatch
from io import StringIO
from pathlib import Path, PurePosixPath
from typing import IO, Any
from collections.abc import Callable

from jinja2 import (
    Environment,
    TemplateNotFound,
    TemplateRuntimeError,
    TemplateSyntaxError,
    UndefinedError,
)

from pyinfra import host, logger, state
from pyinfra.api import (
    FileDownloadCommand,
    FileUploadCommand,
    OperationError,
    OperationTypeError,
    OperationValueError,
    QuoteString,
    RsyncCommand,
    StringCommand,
    operation,
)
from pyinfra.api.command import make_formatted_string_command
from pyinfra.api.output import format_text
from pyinfra.context import ctx_config
from pyinfra.api.util import (
    get_call_location,
    get_file_io,
    get_file_md5,
    get_file_sha1,
    get_file_sha256,
    get_path_permissions_mode,
    get_template,
    memoize,
)
from pyinfra.facts.files import (
    MARKER_BEGIN_DEFAULT,
    MARKER_DEFAULT,
    MARKER_END_DEFAULT,
    Block,
    Directory,
    File,
    FileContents,
    FileDict,
    FindFiles,
    FindInFile,
    FindLinks,
    Flags,
    Link,
    Md5File,
    SameFile,
    Sha1File,
    Sha256File,
    Sha384File,
)
from pyinfra.facts.server import Date, Which

from .util import files as file_utils
from .util.files import (
    MetadataTimeField,
    adjust_regex,
    apply_symbolic_mode,
    ensure_mode_int,
    generate_diff,
    get_backup_extension,
    get_timestamp,
    sed_delete,
    sed_replace,
    strip_regex_anchors,
    unix_path_join,
)


def _owner_differs(name: str, numeric_id: int | None, wanted: str | int) -> bool:
    if isinstance(wanted, int):
        return numeric_id != wanted
    if name == wanted:
        return False
    # chown treats a string of digits as an ID when no such name exists
    return not (wanted.isascii() and wanted.isdigit() and numeric_id == int(wanted))


def _get_ownership_changes(
    info: FileDict,
    user: str | int | None,
    group: str | int | None,
) -> tuple[bool, bool]:
    return (
        user is not None and _owner_differs(info["user"], info.get("uid"), user),
        group is not None and _owner_differs(info["group"], info.get("gid"), group),
    )


@operation()
def download(
    src: str,
    dest: str,
    user: str | int | None = None,
    group: str | int | None = None,
    mode: int | str | None = None,
    cache_time: int | None = None,
    force=False,
    sha384sum: str | None = None,
    sha256sum: str | None = None,
    sha1sum: str | None = None,
    md5sum: str | None = None,
    headers: dict[str, str] | None = None,
    insecure=False,
    proxy: str | None = None,
    limit_rate: str | None = None,
    temp_dir: str | Path | None = None,
    extra_curl_args: dict[str, str] | None = None,
    extra_wget_args: dict[str, str] | None = None,
):
    """
    Download files from remote locations using ``curl`` or ``wget``.

    + src: source URL of the file
    + dest: where to save the file
    + user: username or UID to own the files
    + group: group name or GID to own the files
    + mode: permissions of the files
    + cache_time: if the file exists already, re-download after this time (in seconds)
    + force: always download the file, even if it already exists
    + sha384sum: sha384 hash to checksum the downloaded file against
    + sha256sum: sha256 hash to checksum the downloaded file against
    + sha1sum: sha1 hash to checksum the downloaded file against
    + md5sum: md5 hash to checksum the downloaded file against
    + headers: optional dictionary of headers to set for the HTTP request
    + insecure: disable SSL verification for the HTTP request
    + proxy: simple HTTP proxy through which we can download files, form `http://<yourproxy>:<port>`
    + limit_rate: cap the download bandwidth, accepts the curl/wget format (e.g. ``1M``, ``500k``)
    + temp_dir: use this custom temporary directory during the download
    + extra_curl_args: optional dictionary with custom arguments for curl
    + extra_wget_args: optional dictionary with custom arguments for wget

    **Example:**

    .. code:: python

        from pyinfra.operations import files
        files.download(
            name="Download the Docker repo file",
            src="https://download.docker.com/linux/centos/docker-ce.repo",
            dest="/etc/yum.repos.d/docker-ce.repo",
        )
    """

    mode = ensure_mode_int(mode)
    info = host.get_fact(File, path=dest)

    # Destination is a directory?
    if info is False:
        raise OperationError(
            f"Destination {dest} already exists and is not a file",
        )

    # Do we download the file? Force by default
    download = force

    # Doesn't exist, lets download it
    if info is None:
        download = True

    # Destination file exists & cache_time: check when the file was last modified,
    # download if old
    else:
        if cache_time:
            server_date = host.get_fact(Date)
            server_date_utc = server_date.astimezone(UTC) if server_date.tzinfo else server_date
            try:
                ctime = server_date_utc.replace(tzinfo=None) - timedelta(
                    seconds=cache_time,
                )
            except OverflowError:
                ctime = datetime.min if cache_time > 0 else datetime.max
            if info["mtime"] and info["mtime"] < ctime:
                download = True

        if sha1sum:
            if sha1sum != host.get_fact(Sha1File, path=dest):
                download = True

        if sha256sum:
            if sha256sum != host.get_fact(Sha256File, path=dest):
                download = True

        if sha384sum:
            if sha384sum != host.get_fact(Sha384File, path=dest):
                download = True

        if md5sum:
            if md5sum != host.get_fact(Md5File, path=dest):
                download = True

    # If we download, always do user/group/mode as SSH user may be different
    if download:
        # Use explicit temp_dir if provided, otherwise fall back to _temp_dir global argument
        effective_temp_dir = temp_dir
        if effective_temp_dir is None and host.current_op_global_arguments:
            effective_temp_dir = host.current_op_global_arguments.get("_temp_dir")
        temp_file = host.get_temp_filename(
            dest, temp_directory=str(effective_temp_dir) if effective_temp_dir is not None else None
        )

        curl_args: list[str | StringCommand] = ["-sSLf"]
        wget_args: list[str | StringCommand] = ["-q"]

        if extra_curl_args:
            for key, value in extra_curl_args.items():
                curl_args.append(StringCommand(key, QuoteString(value)))

        if extra_wget_args:
            for key, value in extra_wget_args.items():
                wget_args.append(StringCommand(key, QuoteString(value)))

        if proxy:
            curl_args.append(f"--proxy {proxy}")
            wget_args.append("-e use_proxy=yes")
            wget_args.append(f"-e http_proxy={proxy}")

        if insecure:
            curl_args.append("--insecure")
            wget_args.append("--no-check-certificate")

        if limit_rate:
            curl_args.append(StringCommand("--limit-rate", QuoteString(limit_rate)))
            wget_args.append(StringCommand("--limit-rate", QuoteString(limit_rate)))

        if headers:
            for key, value in headers.items():
                header_arg = StringCommand("--header", QuoteString(f"{key}: {value}"))
                curl_args.append(header_arg)
                wget_args.append(header_arg)

        curl_command = make_formatted_string_command(
            "curl {0} {1} -o {2}",
            StringCommand(*curl_args),
            QuoteString(src),
            QuoteString(temp_file),
        )
        wget_command = make_formatted_string_command(
            "wget {0} {1} -O {2} || ( rm -f {2} ; exit 1 )",
            StringCommand(*wget_args),
            QuoteString(src),
            QuoteString(temp_file),
        )

        if host.get_fact(Which, command="curl"):
            yield curl_command
        elif host.get_fact(Which, command="wget"):
            yield wget_command
        else:
            yield f"( {curl_command} ) || ( {wget_command} )"

        # Verify the downloaded temp file before moving it into place so a bad
        # download never replaces the destination or has metadata applied to it.
        if sha1sum:
            yield make_formatted_string_command(
                (
                    "(( sha1sum {0} 2> /dev/null || shasum {0} || sha1 {0} ) | grep {1} ) "
                    "|| ( echo {2} && exit 1 )"
                ),
                QuoteString(temp_file),
                sha1sum,
                QuoteString("SHA1 did not match!"),
            )

        if sha256sum:
            yield make_formatted_string_command(
                (
                    "(( sha256sum {0} 2> /dev/null || shasum -a 256 {0} || sha256 {0} ) "
                    "| grep {1} ) || ( echo {2} && exit 1 )"
                ),
                QuoteString(temp_file),
                sha256sum,
                QuoteString("SHA256 did not match!"),
            )

        if sha384sum:
            yield make_formatted_string_command(
                (
                    "(( sha384sum {0} 2> /dev/null || shasum -a 384 {0} ) "
                    "| grep {1} ) || ( echo {2} && exit 1 )"
                ),
                QuoteString(temp_file),
                sha384sum,
                QuoteString("SHA384 did not match!"),
            )

        if md5sum:
            yield make_formatted_string_command(
                ("(( md5sum {0} 2> /dev/null || md5 {0} ) | grep {1} ) || ( echo {2} && exit 1 )"),
                QuoteString(temp_file),
                md5sum,
                QuoteString("MD5 did not match!"),
            )

        yield StringCommand("mv", QuoteString(temp_file), QuoteString(dest))

        if user is not None or group is not None:
            yield file_utils.chown(dest, user, group)

        if mode:
            yield file_utils.chmod(dest, mode)
    else:
        # No re-download needed, but still reconcile ownership + mode against the
        # existing file so a changed mode/user/group argument takes effect
        # without forcing a re-download. See issue #1200.
        assert info is not None  # narrowed: download=True covers info is None
        changed = False

        if any(_get_ownership_changes(info, user, group)):
            yield file_utils.chown(dest, user, group)
            changed = True

        if mode and info["mode"] != mode:
            yield file_utils.chmod(dest, mode)
            changed = True

        if not changed:
            host.noop(f"file {dest} has already been downloaded")


@operation()
def line(
    path: str,
    line: str,
    present=True,
    replace: str | None = None,
    flags: list[str] | None = None,
    backup: bool | str | None = False,
    interpolate_variables=False,
    escape_regex_characters=False,
    ensure_newline=False,
    extended_regex=False,
):
    """
    Ensure lines in files using grep to locate and sed to replace.

    + path: target remote file to edit
    + line: string or regex matching the target line
    + present: whether the line should be in the file
    + replace: text to replace entire matching lines when ``present=True``
    + flags: list of flags to pass to sed when replacing/deleting
    + backup: whether to backup the file (see below)
    + interpolate_variables: whether to interpolate variables in ``replace``
    + escape_regex_characters: whether to escape regex characters from the matching line
    + ensure_newline: ensures that the appended line is on a new line
    + extended_regex: pass ``-E`` to ``grep`` and ``sed`` so quantifiers like ``+`` and
      ``?`` and groups like ``(a|b)`` work without backslash escaping. Defaults to ``False``
      (basic regular expressions) for backward compatibility.

    Regex line matching:
        Unless line matches a line (starts with ^, ends $), pyinfra will wrap it such that
        it does, like: ``^.*LINE.*$``. This means we don't swap parts of lines out. To
        change bits of lines, see ``files.replace``.

        Because of this wrapping, ``line="foo"`` also matches a commented-out ``#foo`` or
        any line that merely contains ``foo``. To match a whole line exactly, anchor it
        yourself with ``^`` and/or ``$`` (eg ``line="^foo$"``); the anchors are used only
        for matching and are stripped before the line is appended to the file.

    Regex line escaping:
        If matching special characters (eg a crontab line containing ``*``), remember to escape
        it first using Python's ``re.escape``.

    Backup:
        If set to ``True``, any editing of the file will place an old copy with the ISO
        date (taken from the machine running ``pyinfra``) appended as the extension. If
        you pass a string value this will be used as the extension of the backed up file.

    Append:
        If ``line`` is not in the file but we want it (``present`` set to ``True``), then
        it will be append to the end of the file.

    Ensure new line:
        This will ensure that the ``line`` being appended is always on a separate new
        line in case the file doesn't end with a newline character.


    **Examples:**

    .. code:: python

        # prepare to do some maintenance
        maintenance_line = "SYSTEM IS DOWN FOR MAINTENANCE"
        files.line(
            name="Add the down-for-maintenance line in /etc/motd",
            path="/etc/motd",
            line=maintenance_line,
        )

        # Then, after the maintenance is done, remove the maintenance line
        files.line(
            name="Remove the down-for-maintenance line in /etc/motd",
            path="/etc/motd",
            line=maintenance_line,
            replace="",
            present=False,
        )

        # example where there is '*' in the line
        files.line(
            name="Ensure /netboot/nfs is in /etc/exports",
            path="/etc/exports",
            line=r"/netboot/nfs .*",
            replace="/netboot/nfs *(ro,sync,no_wdelay,insecure_locks,no_root_squash,"
            "insecure,no_subtree_check)",
        )

        files.line(
            name="Ensure myweb can run /usr/bin/python3 without password",
            path="/etc/sudoers",
            line=r"myweb .*",
            replace="myweb ALL=(ALL) NOPASSWD: /usr/bin/python3",
        )

        # example when there are double quotes (")
        line = 'QUOTAUSER=""'
        files.line(
            name="Example with double quotes (")",
            path="/etc/adduser.conf",
            line="^{}$".format(line),
            replace=line,
        )
    """

    match_line = adjust_regex(line, escape_regex_characters, extended_regex)
    # The diff preview uses Python regexes, which need the extended style of escaping
    preview_regex = adjust_regex(line, escape_regex_characters)
    #
    # if escape_regex_characters:
    #     match_line = re.sub(r"([\.\\\+\*\?\[\^\]\$\(\)\{\}\-])", r"\\\1", match_line)
    #
    # # Ensure we're matching a whole line, note: match may be a partial line so we
    # # put any matches on either side.
    # if not match_line.startswith("^"):
    #     match_line = "^.*{0}".format(match_line)
    # if not match_line.endswith("$"):
    #     match_line = "{0}.*$".format(match_line)

    # Is there a matching line in this file?
    present_lines = host.get_fact(
        FindInFile,
        path=path,
        pattern=match_line,
        interpolate_variables=interpolate_variables,
        extended_regex=extended_regex,
    )

    # If replace present, use that over the matching line
    if replace:
        line = replace
    # We must provide some kind of replace to sed_replace_command below
    else:
        replace = ""
        # `line` is the regex used to match; when appending it as a literal we must
        # drop the anchors a user added to match a whole line (eg `^foo$`), otherwise
        # they leak into the file. Skip when escaping, where the line is taken literally.
        if not escape_regex_characters:
            line = strip_regex_anchors(line)

    # Save commands for re-use in dynamic script when file not present at fact stage
    if ensure_newline:
        echo_command = make_formatted_string_command(
            "( [ $(tail -c1 {1} | wc -l) -eq 0 ] && echo ; echo {0} ) >> {1}",
            f'"{line}"' if interpolate_variables else QuoteString(line),
            QuoteString(path),
        )
    else:
        echo_command = make_formatted_string_command(
            "echo {0} >> {1}",
            f'"{line}"' if interpolate_variables else QuoteString(line),
            QuoteString(path),
        )

    backup_extension = get_backup_extension(backup)
    if backup_extension:
        backup_filename = f"{path}.{backup_extension}"
        echo_command = StringCommand(
            make_formatted_string_command(
                "cp {0} {1} && ",
                QuoteString(path),
                QuoteString(backup_filename),
            ),
            echo_command,
        )

    sed_replace_command = sed_replace(
        path,
        match_line,
        replace,
        flags=flags,
        backup=backup_extension or False,
        interpolate_variables=interpolate_variables,
        extended_regex=extended_regex,
    )

    # No line and we want it, append it
    if not present_lines and present:
        # If we're doing replacement, only append if the *replacement* line
        # does not exist (as we are appending the replacement).
        if replace:
            # Ensure replace explicitly matches a whole line
            replace_line = replace
            if not replace_line.startswith("^"):
                replace_line = f"^{replace_line}"
            if not replace_line.endswith("$"):
                replace_line = f"{replace_line}$"

            present_lines = host.get_fact(
                FindInFile,
                path=path,
                pattern=replace_line,
                interpolate_variables=interpolate_variables,
                extended_regex=extended_regex,
            )

        if not present_lines:
            yield echo_command
        else:
            host.noop(f'line "{replace or line}" exists in {path}')

    # Line(s) exists and we want to remove them
    elif present_lines and not present:
        if state.config.DIFF:
            host.log(f"Will Remove lines in {format_text(path, bold=True)}", logger.info)
            host.log_diff("\n".join(generate_diff(present_lines, [])))
        yield sed_delete(
            path,
            match_line,
            "",
            flags=flags,
            backup=backup_extension or False,
            interpolate_variables=interpolate_variables,
            extended_regex=extended_regex,
        )

    # Line(s) exists and we have want to ensure they're correct
    elif present_lines and present:
        # If any of lines are different, sed replace them
        if replace and any(line != replace for line in present_lines):
            if state.config.DIFF:
                host.log(f"Will replace lines in {format_text(path, bold=True)}", logger.info)
                new_lines = [re.sub(preview_regex, replace, line) for line in present_lines]
                host.log_diff("\n".join(generate_diff(present_lines, new_lines)))
            yield sed_replace_command
        else:
            host.noop(f'line "{replace or line}" exists in {path}')


@operation()
def replace(
    path: str,
    text: str | None = None,
    replace: str | None = None,
    flags: list[str] | None = None,
    backup: bool | str | None = False,
    interpolate_variables=False,
    extended_regex=False,
    match=None,  # deprecated
):
    """
    Replace contents of a file using ``sed``.

    + path: target remote file to edit
    + text: text/regex to match against
    + replace: text to replace with
    + flags: list of flags to pass to sed
    + backup: whether to backup the file (see below)
    + interpolate_variables: whether to interpolate variables in ``replace``
    + extended_regex: pass ``-E`` to ``grep`` and ``sed`` so quantifiers like ``+`` and
      ``?`` and groups like ``(a|b)`` work without backslash escaping. Defaults to ``False``
      (basic regular expressions) for backward compatibility.

    Backup:
        If set to ``True``, any editing of the file will place an old copy with the ISO
        date (taken from the machine running ``pyinfra``) appended as the extension. If
        you pass a string value this will be used as the extension of the backed up file.

    Backreferences:
        ``replace`` is passed to ``sed`` as is, so it can use backreferences like ``\\1`` to
        insert the groups matched by ``text``. Write it as a raw string (``r"\\1"``): in a
        normal Python string ``"\\1"`` is a control character, not a backslash and ``1``.

    **Examples:**

    .. code:: python

        files.replace(
            name="Change part of a line in a file",
            path="/etc/motd",
            text="verboten",
            replace="forbidden",
        )

        # The matched line goes back into the replacement with \\1. Once the line is
        # commented out, ``text`` no longer matches it, so a second run changes nothing.
        files.replace(
            name="Comment out the PasswordAuthentication line",
            path="/etc/ssh/sshd_config",
            text=r"^(PasswordAuthentication .*)$",
            replace=r"# \\1",
            extended_regex=True,
        )
    """

    if text is None and match:
        text = match
        logger.warning(
            (
                "The `match` argument has been replaced by "
                f"`text` in the `files.replace` operation ({get_call_location()})"
            ),
        )

    if text is None:
        raise TypeError("Missing argument `text` required in `files.replace` operation")

    if replace is None:
        raise TypeError("Missing argument `replace` required in `files.replace` operation")

    backup_extension = get_backup_extension(backup)

    existing_lines = host.get_fact(
        FindInFile,
        path=path,
        pattern=text,
        interpolate_variables=interpolate_variables,
        extended_regex=extended_regex,
    )

    # Only do the replacement if the file does not exist (it may be created earlier)
    # or we have matching lines.
    if existing_lines is None or existing_lines:
        yield sed_replace(
            path,
            text,
            replace,
            flags=flags,
            backup=backup_extension or False,
            interpolate_variables=interpolate_variables,
            extended_regex=extended_regex,
        )
    else:
        host.noop(f'string "{text}" does not exist in {path}')


def _path_in_excluded_dir(
    remote_path: str,
    dest: str,
    exclude_dir: list[str] | tuple[str] | None,
    include_self: bool = False,
) -> bool:
    if not exclude_dir:
        return False
    try:
        relative = PurePosixPath(remote_path).relative_to(PurePosixPath(dest))
    except ValueError:
        return False
    parts = relative.parts if include_self else relative.parts[:-1]
    for index in range(1, len(parts) + 1):
        parent = "/".join(parts[:index])
        if any(fnmatch(parent, match) for match in exclude_dir):
            return True
    return False


@operation()
def sync(
    src: str,
    dest: str,
    user: str | None = None,
    group: str | None = None,
    mode: str | None = None,
    dir_mode: str | None = None,
    delete=False,
    exclude: str | list[str] | tuple[str] | None = None,
    exclude_dir: str | list[str] | tuple[str] | None = None,
    add_deploy_dir=True,
):
    """
    Syncs a local directory with a remote one, with delete support. Note that delete will
    remove extra files and symlinks on the remote side, but not extra directories.

    + src: local directory to sync
    + dest: remote directory to sync to
    + user: user to own the files and directories
    + group: group to own the files and directories
    + mode: permissions of the files (also used as fallback for directories if ``dir_mode``
      is not specified)
    + dir_mode: permissions of the directories
    + delete: delete remote files and symlinks not present locally
    + exclude: string or list/tuple of strings to match & exclude files (eg ``*.pyc``)
    + exclude_dir: string or list/tuple of strings to match & exclude directories (eg node_modules)
    + add_deploy_dir: interpret src as relative to deploy directory instead of current directory

    **Example:**

    .. code:: python

        # Sync local files/tempdir to remote /tmp/tempdir
        files.sync(
            name="Sync a local directory with remote",
            src="files/tempdir",
            dest="/tmp/tempdir",
        )

    Note: ``exclude`` and ``exclude_dir`` use ``fnmatch`` behind the scenes to do the filtering.

    + ``exclude`` matches against the filename.
    + ``exclude_dir`` matches against the path of the directory, relative to ``src``.
      Since fnmatch does not treat path separators (``/`` or ``\\``) as special characters,
      excluding all directories matching a given name, however deep under ``src`` they are,
      can be done for example with ``exclude_dir=["__pycache__", "*/__pycache__"]``

    Symlinks:
        Local symlinks (both to files and directories) are synced to the remote as symlinks,
        preserving the link target as-is (relative or absolute). Symlinked directories are not
        traversed. When ``delete=True``, remote symlinks not present locally are also removed.

    """
    original_src = src  # Keep a copy to reference in errors
    src_path = Path(src)

    # Add deploy directory?
    if add_deploy_dir and state.cwd:
        src_path = Path(state.cwd) / src_path

    # Ensure the source directory exists
    if not src_path.is_dir():
        raise OSError(f"No such directory: {original_src}")

    # Ensure exclude is a list/tuple
    if exclude is not None:
        if not isinstance(exclude, (list, tuple)):
            exclude = [exclude]

    # Ensure exclude_dir is a list/tuple
    if exclude_dir is not None:
        if not isinstance(exclude_dir, (list, tuple)):
            exclude_dir = [exclude_dir]

    put_files = []
    put_links = []  # List of (remote_path, link_target) tuples
    ensure_dirnames = []
    for dirpath, dirnames, filenames in os.walk(src_path, topdown=True, followlinks=False):
        dirpath_path = Path(dirpath)
        remote_dirpath = dirpath_path.relative_to(src_path).as_posix()

        # Filter excluded dirs and detect directory symlinks
        for child_dir in dirnames[:]:
            # Build the remote-style relative path from the local paths,
            # converting to posix only for matching against ``exclude_dir``.
            child_path = (dirpath_path / child_dir).relative_to(src_path).as_posix()
            if exclude_dir and any(fnmatch(child_path, match) for match in exclude_dir):
                dirnames.remove(child_dir)
                continue

            # Check if this directory is actually a symlink
            local_dir_path = dirpath_path / child_dir
            if local_dir_path.is_symlink():
                remote_link_path = unix_path_join(
                    *[item for item in (dest, remote_dirpath, child_dir) if item and item != "."]
                )
                link_target = os.readlink(local_dir_path)
                put_links.append((remote_link_path, link_target))
                dirnames.remove(child_dir)  # Don't traverse into symlinked directories

        if remote_dirpath and remote_dirpath != ".":
            ensure_dirnames.append((remote_dirpath, get_path_permissions_mode(dirpath)))

        for filename in filenames:
            full_filename = dirpath_path / filename
            full_filename_str = str(full_filename)

            # Should we exclude this file?
            if exclude and any(fnmatch(full_filename_str, match) for match in exclude):
                continue

            remote_full_filename = unix_path_join(
                *[item for item in (dest, remote_dirpath, filename) if item and item != "."]
            )

            # Check if this is a symlink
            if full_filename.is_symlink():
                link_target = os.readlink(full_filename)
                put_links.append((remote_full_filename, link_target))
            else:
                put_files.append((full_filename_str, remote_full_filename))

    # Ensure the destination directory - if the destination is a link, ensure
    # the link target is a directory.
    dest_to_ensure = dest
    dest_link_info = host.get_fact(Link, path=dest)
    if dest_link_info:
        dest_to_ensure = dest_link_info["link_target"]

    yield from directory._inner(
        path=dest_to_ensure,
        user=user,
        group=group,
        mode=dir_mode or mode or get_path_permissions_mode(str(src_path)),
    )

    # Ensure any remote dirnames
    for dir_path_curr, dir_mode_curr in ensure_dirnames:
        yield from directory._inner(
            path=unix_path_join(dest, dir_path_curr),
            user=user,
            group=group,
            mode=dir_mode or mode or dir_mode_curr,
        )

    # Create symlinks on remote (do this after directories but before files
    # so that symlinks to directories are created before we try to put files in them)
    for remote_link, link_target in put_links:
        yield from link._inner(
            path=remote_link,
            target=link_target,
            user=user,
            group=group,
            create_remote_dir=False,  # handled above
            # Note: symlink permissions are typically ignored on most Unix systems
        )

    # Put each file combination
    for local_filename, remote_filename in put_files:
        yield from put._inner(
            src=local_filename,
            dest=remote_filename,
            user=user,
            group=group,
            mode=mode or get_path_permissions_mode(local_filename),
            add_deploy_dir=False,
            create_remote_dir=False,  # handled above
        )

    # Delete any extra files and symlinks
    if delete:
        remote_filenames = set(host.get_fact(FindFiles, path=dest) or [])
        remote_links = set(host.get_fact(FindLinks, path=dest) or [])
        wanted_filenames = set([remote_filename for _, remote_filename in put_files])
        wanted_links = set([remote_link for remote_link, _ in put_links])

        # Delete extra files
        files_to_delete = remote_filenames - wanted_filenames
        for filename in files_to_delete:
            # Should we exclude this file or its directory?
            if exclude and any(fnmatch(filename, match) for match in exclude):
                continue
            if _path_in_excluded_dir(filename, dest, exclude_dir):
                continue

            yield from file._inner(path=filename, present=False)

        # Delete extra symlinks
        links_to_delete = remote_links - wanted_links
        for linkname in links_to_delete:
            # Should we exclude this link or its directory?
            if exclude and any(fnmatch(linkname, match) for match in exclude):
                continue
            if _path_in_excluded_dir(linkname, dest, exclude_dir, include_self=True):
                continue

            yield from link._inner(path=linkname, present=False)


@memoize
def show_rsync_warning() -> None:
    logger.warning(
        "The `files.rsync` operation is in alpha and deletes extra remote files by default!"
    )


@operation(is_idempotent=False)
def rsync(src: str, dest: str, flags: list[str] | None = None):
    """
    Use ``rsync`` to sync a local directory to the remote system. This operation will actually call
    the ``rsync`` binary on your system.

    .. important::
        The ``files.rsync`` operation is in alpha, and only supported using SSH
        or ``@local`` connectors. When using the SSH connector, rsync will automatically use the
        StrictHostKeyChecking setting, config and known_hosts file (when specified).

    .. warning::
        The default flags are ``["-ax", "--delete"]``, so remote files missing from ``src`` are
        deleted. Pass ``flags=["-ax"]`` to preserve extra remote files.

    .. caution::
        When using SSH, the ``files.rsync`` operation only supports the ``sudo``, ``sudo_user``,
        and ``sudo_password`` global arguments.
    """

    if flags is None:
        flags = ["-ax", "--delete"]
    show_rsync_warning()

    try:
        host.check_can_rsync()
    except NotImplementedError as e:
        raise OperationError(*e.args)

    yield RsyncCommand(src, dest, flags)


def _create_remote_dir(remote_filename, user, group):
    # Always use POSIX style path as local might be Windows, remote always *nix
    remote_dirname = posixpath.dirname(remote_filename)
    if remote_dirname:
        yield from directory._inner(
            path=remote_dirname,
            user=user,
            group=group,
            _no_check_owner_mode=True,  # don't check existing user/mode
            _no_fail_on_link=True,  # don't fail if the path is a link
        )


def _file_equal(local_path: str | IO[Any] | None, remote_path: str) -> bool:
    if local_path is None:
        return False
    for fact, get_sum in [
        (Sha1File, get_file_sha1),
        (Md5File, get_file_md5),
        (Sha256File, get_file_sha256),
    ]:
        remote_sum = host.get_fact(fact, path=remote_path)
        if remote_sum:
            local_sum = get_sum(local_path)
            return local_sum == remote_sum
    return False


def _remote_file_equal(remote_path_a: str, remote_path_b: str) -> bool:
    for fact in [Sha1File, Md5File, Sha256File]:
        sum_a = host.get_fact(fact, path=remote_path_a)
        sum_b = host.get_fact(fact, path=remote_path_b)
        if sum_a and sum_b:
            return sum_a == sum_b
    return False


@operation(
    # We don't (currently) cache the local state, so there's nothing we can
    # update to flag the local file as present.
    is_idempotent=False,
)
def get(
    src: str,
    dest: str,
    add_deploy_dir=True,
    create_local_dir=False,
    force=False,
):
    """
    Download a file from the remote system.

    + src: the remote filename to download
    + dest: the local filename to download the file to
    + add_deploy_dir: dest is relative to the deploy directory
    + create_local_dir: create the local directory if it doesn't exist
    + force: always download the file, even if the local copy matches

    Note:
        This operation is not suitable for large files as it may involve copying
        the remote file before downloading it.

    **Example:**

    .. code:: python

        files.get(
            name="Download a file from a remote",
            src="/etc/centos-release",
            dest="/tmp/whocares",
        )
    """

    if add_deploy_dir and state.cwd:
        dest = os.path.join(state.cwd, dest)

    if create_local_dir:
        local_pathname = Path(dest).parent
        if not local_pathname.exists():
            local_pathname.mkdir(parents=True)

    remote_file = host.get_fact(File, path=src)

    # Use _temp_dir global argument if provided
    temp_dir = None
    if host.current_op_global_arguments:
        temp_dir = host.current_op_global_arguments.get("_temp_dir")

    # No remote file, so assume exists and download it "blind"
    if not remote_file or force:
        yield FileDownloadCommand(
            src, dest, remote_temp_filename=host.get_temp_filename(dest, temp_directory=temp_dir)
        )

    # No local file, so always download
    elif not Path(dest).exists():
        yield FileDownloadCommand(
            src, dest, remote_temp_filename=host.get_temp_filename(dest, temp_directory=temp_dir)
        )

    # Remote file exists - check if it matches our local
    else:
        # Check hash sum, download if needed
        if not _file_equal(dest, src):
            yield FileDownloadCommand(
                src,
                dest,
                remote_temp_filename=host.get_temp_filename(dest, temp_directory=temp_dir),
            )
        else:
            host.noop(f"file {dest} has already been downloaded")


def _canonicalize_timespec(field: MetadataTimeField, local_file, timespec):
    if isinstance(timespec, datetime):
        if not timespec.tzinfo:
            # specify remote host timezone
            timespec_with_tz = timespec.replace(tzinfo=host.get_fact(Date).tzinfo)
            return timespec_with_tz
        else:
            return timespec
    elif isinstance(timespec, bool) and timespec:
        lf_ts = (
            os.stat(local_file).st_atime
            if field is MetadataTimeField.ATIME
            else os.stat(local_file).st_mtime
        )
        return datetime.fromtimestamp(lf_ts, tz=UTC)
    else:
        try:
            isodatetime = datetime.fromisoformat(timespec)
            if not isodatetime.tzinfo:
                return isodatetime.replace(tzinfo=host.get_fact(Date).tzinfo)
            else:
                return isodatetime
        except ValueError:
            try:
                timestamp = float(timespec)
                return datetime.fromtimestamp(timestamp, tz=UTC)
            except ValueError:
                # verify there is a remote file matching path in timesrc
                ref_file = host.get_fact(File, path=timespec)
                if ref_file:
                    if field is MetadataTimeField.ATIME:
                        assert ref_file["atime"] is not None
                        return ref_file["atime"].replace(tzinfo=UTC)
                    else:
                        assert ref_file["mtime"] is not None
                        return ref_file["mtime"].replace(tzinfo=UTC)
                else:
                    raise ValueError(f"Bad argument for `timespec`: {timespec}")


# returns True for a visible difference in the second field between the datetime values
#   in the ref's TZ
def _times_differ_in_s(ref, cand):
    assert ref.tzinfo and cand.tzinfo
    cand_in_ref_tz = cand.astimezone(ref.tzinfo)
    return (abs((cand_in_ref_tz - ref).total_seconds()) >= 1.0) or (
        ref.second != cand_in_ref_tz.second
    )


@operation()
def put(
    src: str | IO[Any],
    dest: str,
    user: str | int | None = None,
    group: str | int | None = None,
    mode: int | str | bool | None = None,
    add_deploy_dir=True,
    create_remote_dir=True,
    force=False,
    assume_exists=False,
    atime: datetime | float | int | str | bool | None = None,
    mtime: datetime | float | int | str | bool | None = None,
):
    """
    Upload a local file, or file-like object, to the remote system.

    + src: filename or IO-like object to upload
    + dest: remote filename to upload to
    + user: username or UID to own the files
    + group: group name or GID to own the files
    + mode: permissions of the files, use ``True`` to copy the local file
    + add_deploy_dir: src is relative to the deploy directory
    + create_remote_dir: create the remote directory if it doesn't exist
    + force: always upload the file, even if the remote copy matches
    + assume_exists: whether to assume the local file exists
    + atime: value of atime the file should have, use ``True`` to match the local file
    + mtime: value of mtime the file should have, use ``True`` to match the local file

    ``dest``:
        If this is a directory that already exists on the remote side, or the
        destination ends with a trailing slash, the file will be uploaded to
        that directory with the same filename.

    ``mode``:
        When set to ``True`` the permissions of the local file are applied to the
        remote file after the upload is complete.  If set to an octal value with
        digits for at least user, group, and other, either as an ``int`` or
        ``str``, those permissions will be used.

    ``create_remote_dir``:
        If the remote directory does not exist it will be created using the same
        user & group as passed to ``files.put``. The mode will *not* be copied over,
        if this is required call ``files.directory`` separately.

    ``atime`` and ``mtime``:
        When set to values other than ``False`` or ``None``, the respective metadata
        fields on the remote file will updated accordingly.  Timestamp values are
        considered equivalent if the difference is less than one second and they have
        the identical number in the seconds field.  If set to ``True`` the local
        file is the source of the value.  Otherwise, these values can be provided as
        ``datetime`` objects, POSIX timestamps, or strings that can be parsed into
        either of these date and time specifications.  They can also be reference file
        paths on the remote host, as with the ``-r`` argument to ``touch``.  If a
        ``datetime`` argument has no ``tzinfo`` value (i.e., it is naive), it is
        assumed to be in the remote host's local timezone.  There is no shortcut for
        setting both ``atime` and ``mtime`` values with a single time specification,
        unlike the native ``touch`` command.

    Notes:
        This operation is not suitable for large files as it may involve copying
        the file before uploading it.

        Currently, if the mode argument is anything other than a ``bool`` or a full
        octal permission set and the remote file exists, the operation will always
        behave as if the remote file does not match the specified permissions and
        requires a change.

        If the ``atime`` argument is set for a given file, unless the remote
        filesystem is mounted ``noatime`` or ``relatime``, multiple runs of this
        operation will trigger the change detection for that file, since the act of
        reading and checksumming the file will cause the host OS to update the file's
        ``atime``.

    **Examples:**

    .. code:: python

        files.put(
            name="Update the message of the day file",
            src="files/motd",
            dest="/etc/motd",
            mode="644",
        )

        files.put(
            name="Upload a StringIO object",
            src=StringIO("file contents"),
            dest="/etc/motd",
        )
    """

    # Upload IO objects as-is
    if hasattr(src, "read"):
        local_file = src
        local_sum_path = src

    # Assume string filename
    else:
        assert isinstance(src, (str, Path))
        # Add deploy directory?
        if add_deploy_dir and state.cwd:
            src = os.path.join(state.cwd, src)

        local_file = src

        if Path(local_file).is_file():
            local_sum_path = local_file
        elif assume_exists:
            local_sum_path = None
        else:
            raise OSError(f"No such file: {local_file}")

    if mode is True:
        if isinstance(local_file, str) and Path(local_file).is_file():
            mode = get_path_permissions_mode(local_file)
        else:
            logger.warning(
                (
                    f"No local file exists to get permissions from with `mode=True` ({get_call_location()})"
                ),
            )
    else:
        mode = ensure_mode_int(mode)

    remote_file = host.get_fact(File, path=dest)

    if not remote_file and (
        (isinstance(dest, str) and dest.endswith("/")) or bool(host.get_fact(Directory, path=dest))
    ):
        # A file-like ``src`` has no filename to append to the directory, so the
        # destination is ambiguous. Raise a clear error rather than a bare
        # ``AssertionError`` from the ``isinstance`` check below (#1144).
        if hasattr(src, "read"):
            raise OperationTypeError(
                "When `src` is a file-like object, `dest` must be a full file "
                "path, not a directory",
            )

        dest = unix_path_join(dest, Path(src).name)
        remote_file = host.get_fact(File, path=dest)

    if create_remote_dir:
        yield from _create_remote_dir(dest, user, group)

    # Use _temp_dir global argument if provided
    temp_dir = None
    if host.current_op_global_arguments:
        temp_dir = host.current_op_global_arguments.get("_temp_dir")

    # No remote file, always upload and user/group/mode if supplied
    if not remote_file or force:
        if state.config.DIFF:
            host.log(f"Will create {format_text(dest, bold=True)}", logger.info)

            try:
                with get_file_io(src, "r") as f:
                    desired_lines = f.readlines()

                host.log_diff("\n".join(generate_diff([], desired_lines)))
            except UnicodeDecodeError:
                logger.info("Binary file uploaded")

        yield FileUploadCommand(
            local_file,
            dest,
            remote_temp_filename=host.get_temp_filename(dest, temp_directory=temp_dir),
        )

        if user is not None or group is not None:
            yield file_utils.chown(dest, user, group)

        if mode:
            yield file_utils.chmod(dest, mode)

        # do mtime before atime to ensure atime setting isn't undone by mtime setting
        if mtime:
            yield file_utils.touch(
                dest,
                MetadataTimeField.MTIME,
                _canonicalize_timespec(MetadataTimeField.MTIME, src, mtime),
            )

        if atime:
            yield file_utils.touch(
                dest,
                MetadataTimeField.ATIME,
                _canonicalize_timespec(MetadataTimeField.ATIME, src, atime),
            )

    # File exists, check sum and check user/group/mode/atime/mtime if supplied
    else:
        if not _file_equal(local_sum_path, dest):
            if state.config.DIFF:
                # Generate diff when contents change
                host.log(f"Will modify {format_text(dest, bold=True)}", logger.info)

                try:
                    with get_file_io(src, "r") as f:
                        desired_lines = f.readlines()
                except UnicodeDecodeError:
                    # Not fetching the remote contents here avoids hanging on a binary file
                    logger.info("Binary file modified")
                else:
                    current_contents = host.get_fact(FileContents, path=dest)
                    if current_contents:
                        current_lines = [line + "\n" for line in current_contents]
                    else:
                        current_lines = []

                    host.log_diff("\n".join(generate_diff(current_lines, desired_lines)))

            yield FileUploadCommand(
                local_file,
                dest,
                remote_temp_filename=host.get_temp_filename(dest, temp_directory=temp_dir),
            )

            if user is not None or group is not None:
                yield file_utils.chown(dest, user, group)

            if mode:
                yield file_utils.chmod(dest, mode)

            if mtime:
                yield file_utils.touch(
                    dest,
                    MetadataTimeField.MTIME,
                    _canonicalize_timespec(MetadataTimeField.MTIME, src, mtime),
                )

            if atime:
                yield file_utils.touch(
                    dest,
                    MetadataTimeField.ATIME,
                    _canonicalize_timespec(MetadataTimeField.ATIME, src, atime),
                )

        else:
            changed = False

            # Check mode
            if mode and remote_file["mode"] != mode:
                if state.config.DIFF:
                    logger.info("mode %s", format_text(str(remote_file["mode"]), "red"))
                    logger.info("mode %s", format_text(str(mode), "green"))
                yield file_utils.chmod(dest, mode)
                changed = True

            # Check user/group
            user_changed, group_changed = _get_ownership_changes(remote_file, user, group)
            if user_changed or group_changed:
                if state.config.DIFF:
                    old_status = [remote_file["user"], remote_file["group"]]
                    new_status = [user, group]
                    if user_changed:
                        old_status[0] = format_text(remote_file["user"], "red")
                        new_status[0] = format_text(str(user), "green")
                    if group_changed:
                        old_status[1] = format_text(remote_file["group"], "red")
                        new_status[1] = format_text(str(group), "green")

                    logger.info("chown %s:%s", *old_status)
                    logger.info("chown %s:%s", *new_status)

                yield file_utils.chown(dest, user, group)
                changed = True

            # Check mtime
            if mtime:
                canonical_mtime = _canonicalize_timespec(MetadataTimeField.MTIME, src, mtime)
                assert remote_file["mtime"] is not None
                if _times_differ_in_s(canonical_mtime, remote_file["mtime"].replace(tzinfo=UTC)):
                    if state.config.DIFF:
                        logger.info("mtime %s", format_text(str(remote_file["mtime"]), "red"))
                        logger.info("mtime %s", format_text(str(canonical_mtime), "green"))

                    yield file_utils.touch(dest, MetadataTimeField.MTIME, canonical_mtime)
                    changed = True

            # Check atime
            if atime:
                canonical_atime = _canonicalize_timespec(MetadataTimeField.ATIME, src, atime)
                assert remote_file["atime"] is not None
                if _times_differ_in_s(canonical_atime, remote_file["atime"].replace(tzinfo=UTC)):
                    if state.config.DIFF:
                        logger.info("atime %s", format_text(str(remote_file["atime"]), "red"))
                        logger.info("atime %s", format_text(str(canonical_atime), "green"))

                    yield file_utils.touch(dest, MetadataTimeField.ATIME, canonical_atime)
                    changed = True

            if not changed:
                host.noop(f"file {dest} is already uploaded")


def _read_template_lines(src, jinja_env_kwargs) -> list[str]:
    """
    Returns the source lines of a template for error messages. A template found
    by a custom loader (``src`` is a name, not a local file) is read through that
    loader, so the error is reported instead of a missing-file error.
    """
    loader = (jinja_env_kwargs or {}).get("loader")
    if loader is not None and isinstance(src, str) and not os.path.isfile(src):
        source, _, _ = loader.get_source(Environment(), src)
        return source.splitlines(keepends=True)
    with get_file_io(src, "r") as f:
        return f.readlines()


@operation(_hidden_args=("jinja_globals",))
def template(
    src: str | IO[Any],
    dest: str,
    user: str | None = None,
    group: str | None = None,
    mode: int | str | None = None,
    create_remote_dir: bool = True,
    jinja_env_kwargs: dict[str, Any] | None = None,
    jinja_filters: dict[str, Callable[..., Any]] | None = None,
    jinja_globals: dict[str, Any] | None = None,
    jinja_tests: dict[str, Callable[..., Any]] | None = None,
    **data,
):
    '''
    Generate a template using jinja2 and write it to the remote system.

    + src: template filename or IO-like object
    + dest: remote filename
    + user: user to own the files
    + group: group to own the files
    + mode: permissions of the files
    + create_remote_dir: create the remote directory if it doesn't exist
    + jinja_env_kwargs: keyword arguments to be passed into the jinja Environment()
    + jinja_filters: custom jinja filters, overriding config.JINJA_FILTERS by name
    + jinja_globals: custom jinja globals, overriding config.JINJA_GLOBALS by name
    + jinja_tests: custom jinja tests, overriding config.JINJA_TESTS by name

    ``create_remote_dir``:
        If the remote directory does not exist it will be created using the same
        user & group as passed to ``files.put``. The mode will *not* be copied over,
        if this is required call ``files.directory`` separately.

    ``jinja_env_kwargs``:
        To have more control over how jinja2 renders your template, you can pass
        a dict with arguments that will be passed as keyword args to the jinja2
        `Environment() <https://jinja.palletsprojects.com/en/3.0.x/api/#jinja2.Environment>`_.
        These override matching entries in ``config.JINJA_ENV_KWARGS``.

    ``jinja_filters``, ``jinja_globals``, and ``jinja_tests``:
        Registrations are merged with their corresponding config defaults before
        compiling the template, preserving jinja's built-ins. Per-call entries win
        by name; empty dictionaries add no overrides. Variables passed as render
        data take precedence over globals.

    The ``host``, ``state``, and ``inventory`` objects will be automatically passed to the template.
    To pass additional data or variables, explicitly add them as keyword arguments to the operation
    call itself.

    Notes:
        Common convention is to store templates in a "templates" directory and
        have a filename suffix with '.j2' (for jinja2).

        The default template lookup directory (used with jinjas ``extends``, ``import`` and
        ``include`` statements) is the current working directory.

        If ``jinja_env_kwargs`` includes a custom ``loader`` and ``src`` is a
        template name that does not exist as a local path, that loader searches
        for the name instead of treating ``src`` as a file relative to the
        working directory.

        For information on the template syntax, see
        `the jinja2 docs <https://jinja.palletsprojects.com>`_.

    **Examples:**

    .. code:: python

        files.template(
            name="Create a templated file",
            src="templates/somefile.conf.j2",
            dest="/etc/somefile.conf",
        )

        files.template(
            name="Create service file",
            src="templates/myweb.service.j2",
            dest="/etc/systemd/system/myweb.service",
            mode="755",
            user="root",
            group="root",
        )

        # You can use a (local) file path or an IO-like object as src:
        files.template(
            name="Create a templated file",
            src=StringIO("This is a template file content"),
            dest="/etc/somefile.conf",
        )

        # To pass variables to the template file, just add them to the operation call.
        # You can also use dicts and lists. The .j2 file can use `{{ foo_variable }}`
        # to interpolate them:
        foo_variable = 'This is some foo variable contents'
        foo_dict = {
            "str1": "This is string 1",
            "str2": "This is string 2"
        }
        foo_list = [
            "entry 1",
            "entry 2"
        ]

        template = StringIO("""
        name: "{{ foo_variable }}"
        dict_contents:
            str1: "{{ foo_dict.str1 }}"
            str2: "{{ foo_dict.str2 }}"
        list_contents:
        {% for entry in foo_list %}
            - "{{ entry }}"
        {% endfor %}
        """)

        files.template(
            name="Create a templated file",
            src=template,
            dest="/tmp/foo.yml",
            foo_variable=foo_variable,
            foo_dict=foo_dict,
            foo_list=foo_list
        )

        # Host, state and inventory are automatically passed to the template,
        # no need to explicitly pass them in the operation call:
        template = StringIO("""
        name: "{{ host.name }}"
        list_contents:
        {% for entry in inventory.groups.my_servers %}
            - "{{ entry }}"
        {% endfor %}
        """)

        files.template(
            name="Create a templated file",
            src=template,
            dest="/tmp/foo.yml"
        )
    '''

    template_config = ctx_config.get() if ctx_config.isset() else state.config
    jinja_env_kwargs = {**(template_config.JINJA_ENV_KWARGS or {}), **(jinja_env_kwargs or {})}

    if not hasattr(src, "read") and state.cwd:
        # A custom loader searches by template name. Only absolutize when we
        # will read the file ourselves (no loader, or the path already exists).
        loader = (jinja_env_kwargs or {}).get("loader")
        joined = os.path.join(state.cwd, src)
        if loader is None or os.path.isfile(joined) or os.path.isfile(src):
            src = joined

    # Ensure host/state/inventory are available inside templates (if not set)
    data.setdefault("host", host)
    data.setdefault("state", state)
    data.setdefault("inventory", state.inventory)

    # Render and make file-like it's output
    try:
        output = get_template(
            src,
            jinja_env_kwargs=jinja_env_kwargs,
            jinja_filters={**(template_config.JINJA_FILTERS or {}), **(jinja_filters or {})},
            jinja_globals={**(template_config.JINJA_GLOBALS or {}), **(jinja_globals or {})},
            jinja_tests={**(template_config.JINJA_TESTS or {}), **(jinja_tests or {})},
        ).render(data)
    except TemplateNotFound as e:
        raise OperationError(f"Template not found: {e.name or src}")
    except (TemplateRuntimeError, TemplateSyntaxError, UndefinedError) as e:
        trace_frames = [
            frame
            for frame in traceback.extract_tb(sys.exc_info()[2])
            if frame[2] in ("template", "<module>", "top-level template code")
        ]  # thank you https://github.com/saltstack/salt/blob/master/salt/utils/templates.py

        line_number = trace_frames[-1][1]

        # Quickly read the line in question and one above/below for nicer debugging
        template_lines = _read_template_lines(src, jinja_env_kwargs)

        template_lines = [line.strip() for line in template_lines]
        relevant_lines = template_lines[max(line_number - 2, 0) : line_number + 1]

        raise OperationError(
            "Error in template: {} (L{}): {}\n...\n{}\n...".format(
                src,
                line_number,
                e,
                "\n".join(relevant_lines),
            ),
        ) from None

    output_file = StringIO(output)
    # Set the template attribute for nicer debugging
    output_file.template = src  # type: ignore[attr-defined]

    # Pass to the put function
    yield from put._inner(
        src=output_file,
        dest=dest,
        user=user,
        group=group,
        mode=mode,
        add_deploy_dir=False,
        create_remote_dir=create_remote_dir,
    )


@operation()
def move(src: str, dest: str, overwrite=False):
    """
    Move remote file/directory/link into remote directory

    + src: remote file/directory to move
    + dest: remote directory to move `src` into
    + overwrite: whether to overwrite dest, if present
    """

    if host.get_fact(File, src) is None:
        if state.is_executing:
            raise OperationError(f"src {src} does not exist")
        else:
            logger.info(f"{host.print_prefix}src {src} does not exist yet")

    dest_info = host.get_fact(Directory, dest)
    if dest_info is False:
        raise OperationError(f"dest {dest} is not a directory")
    elif dest_info is None:
        if state.is_executing:
            raise OperationError(f"dest directory {dest} does not exist")
        else:
            logger.info(f"{host.print_prefix}dest directory {dest} does not exist yet")

    full_dest_path = posixpath.join(dest, PurePosixPath(src).name)
    if host.get_fact(File, full_dest_path) is not None:
        if overwrite:
            yield StringCommand("rm", "-rf", QuoteString(full_dest_path))
        else:
            raise OperationError(f"dest {full_dest_path} already exists and `overwrite` is unset")

    yield StringCommand("mv", QuoteString(src), QuoteString(dest))


@operation()
def rename(src: str, dest: str, overwrite=False):
    """
    Rename a remote file/directory/link to a new path

    + src: remote file/directory to rename
    + dest: new path for `src`
    + overwrite: whether to overwrite dest, if present
    """

    if host.get_fact(File, src) is None:
        raise OperationError(f"src {src} does not exist")

    if host.get_fact(File, dest) is not None:
        if overwrite:
            yield StringCommand("rm", "-rf", QuoteString(dest))
        else:
            raise OperationError(f"dest {dest} already exists and `overwrite` is unset")

    yield StringCommand("mv", QuoteString(src), QuoteString(dest))


@operation()
def copy(src: str, dest: str, overwrite=False):
    """
    Copy remote file/directory/link into remote directory

    + src: remote file/directory to copy
    + dest: remote directory to copy `src` into
    + overwrite: whether to overwrite dest, if present
    """
    src_is_dir = host.get_fact(Directory, src)
    src_is_file = host.get_fact(File, src)
    if not src_is_file and not src_is_dir:
        if state.is_executing:
            raise OperationError(f"src {src} does not exist")
        else:
            logger.info(f"{host.print_prefix}src {src} does not exist yet")

    dest_info = host.get_fact(Directory, dest)
    if dest_info is False:
        raise OperationError(f"dest {dest} is not a directory")
    elif dest_info is None:
        if state.is_executing:
            raise OperationError(f"dest directory {dest} does not exist")
        else:
            logger.info(f"{host.print_prefix}dest directory {dest} does not exist yet")

    dest_file_path = posixpath.join(dest, PurePosixPath(src).name)
    dest_file_exists = host.get_fact(File, dest_file_path)
    if dest_file_exists and not overwrite:
        if _remote_file_equal(src, dest_file_path):
            host.noop(f"{dest_file_path} already exists")
            return
        else:
            raise OperationError(f"{dest_file_path} already exists and is different than src")

    cp_cmd = ["cp -r"]

    if overwrite:
        cp_cmd.append("-f")

    yield StringCommand(*cp_cmd, QuoteString(src), QuoteString(dest))


def _validate_path(path):
    try:
        return os.fspath(path)
    except TypeError:
        raise OperationTypeError("`path` must be a string or `os.PathLike` object")


def _raise_or_remove_invalid_path(fs_type, path, force, force_backup, force_backup_dir):
    if force:
        if force_backup:
            backup_path = f"{path}.{get_timestamp()}"
            if force_backup_dir:
                backup_path = PurePosixPath(backup_path).name
                backup_path = f"{force_backup_dir}/{backup_path}"
            yield StringCommand("mv", QuoteString(path), QuoteString(backup_path))
        else:
            yield StringCommand("rm", "-rf", QuoteString(path))
    else:
        raise OperationError(f"{path} exists and is not a {fs_type}")


@operation()
def link(
    path: str,
    target: str | None = None,
    present=True,
    user: str | int | None = None,
    group: str | int | None = None,
    symbolic=True,
    create_remote_dir=True,
    force=False,
    force_backup=True,
    force_backup_dir: str | None = None,
):
    """
    Add/remove/update links.

    + path: the name of the link
    + target: the file/directory the link points to
    + present: whether the link should exist
    + user: username or UID to own the link
    + group: group name or GID to own the link
    + symbolic: whether to make a symbolic link (vs hard link)
    + create_remote_dir: create the remote directory if it doesn't exist
    + force: if the target exists and is not a file, move or remove it and continue
    + force_backup: set to ``False`` to remove any existing non-file when ``force=True``
    + force_backup_dir: directory to move any backup to when ``force=True``

    ``create_remote_dir``:
        If the remote directory does not exist it will be created using the same
        user & group as passed to ``files.put``. The mode will *not* be copied over,
        if this is required call ``files.directory`` separately.

    Source changes:
        If the link exists and points to a different target, pyinfra will remove it and
        recreate a new one pointing to then new target.

    **Examples:**

    .. code:: python

        files.link(
            name="Create link /etc/issue2 that points to /etc/issue",
            path="/etc/issue2",
            target="/etc/issue",
        )
    """

    path = _validate_path(path)

    if present and not target:
        raise OperationError("If present is True target must be provided")

    info = host.get_fact(Link, path=path)

    if info is False and not symbolic and target is not None:
        # The path exists but is not a symlink - it may already be a hard link to the target
        file_info = host.get_fact(File, path=path)
        same_file = host.get_fact(SameFile, path=path, target=target)
        if file_info and same_file:
            info = {**file_info, "link_target": target}

    if info is False:  # not a link
        yield from _raise_or_remove_invalid_path(
            "link",
            path,
            force,
            force_backup,
            force_backup_dir,
        )
        info = None

    add_args = ["ln"]
    if symbolic:
        add_args.append("-s")

    remove_cmd = StringCommand("rm", "-f", QuoteString(path))

    if not present:
        if info:
            yield remove_cmd
        else:
            host.noop("link {link} does not exist")
        return

    assert target is not None  # appease typing QuoteString below
    add_cmd = StringCommand(" ".join(add_args), QuoteString(target), QuoteString(path))

    if info is None:  # create
        if create_remote_dir:
            yield from _create_remote_dir(path, user, group)

        yield add_cmd

        if user is not None or group is not None:
            yield file_utils.chown(path, user, group, dereference=False)

    else:  # edit
        changed = False

        # If the target is wrong, remove & recreate the link
        if not info or info["link_target"] != target:
            changed = True
            yield remove_cmd
            yield add_cmd

        # Check user/group
        if any(_get_ownership_changes(info, user, group)):
            yield file_utils.chown(path, user, group, dereference=False)
            changed = True

        if not changed:
            host.noop(f"link {path} already exists")


@operation()
def file(
    path: str,
    present=True,
    user: str | int | None = None,
    group: str | int | None = None,
    mode: int | str | None = None,
    touch=False,
    create_remote_dir=True,
    force=False,
    force_backup=True,
    force_backup_dir: str | None = None,
):
    """
    Add/remove/update files.

    + path: name/path of the remote file
    + present: whether the file should exist
    + user: username or UID to own the files
    + group: group name or GID to own the files
    + mode: permissions of the files as an integer, eg: 755
    + touch: whether to touch the file
    + create_remote_dir: create the remote directory if it doesn't exist
    + force: if the target exists and is not a file, move or remove it and continue
    + force_backup: set to ``False`` to remove any existing non-file when ``force=True``
    + force_backup_dir: directory to move any backup to when ``force=True``

    ``create_remote_dir``:
        If the remote directory does not exist it will be created using the same
        user & group as passed to ``files.put``. The mode will *not* be copied over,
        if this is required call ``files.directory`` separately.

    **Example:**

    .. code:: python

        # Note: The directory /tmp/secret will get created with the default umask.
        files.file(
            name="Create /tmp/secret/file",
            path="/tmp/secret/file",
            mode="600",
            user="root",
            group="root",
            touch=True,
            create_remote_dir=True,
        )
    """

    path = _validate_path(path)

    mode = ensure_mode_int(mode)
    info = host.get_fact(File, path=path)

    if info is False:  # not a file
        yield from _raise_or_remove_invalid_path(
            "file",
            path,
            force,
            force_backup,
            force_backup_dir,
        )
        info = None

    if not present:
        if info:
            yield StringCommand("rm", "-f", QuoteString(path))
        else:
            host.noop("file {0} does not exist")
        return

    if info is None:  # create
        if create_remote_dir:
            yield from _create_remote_dir(path, user, group)

        yield StringCommand("touch", QuoteString(path))

        if mode:
            yield file_utils.chmod(path, mode)
        if user is not None or group is not None:
            yield file_utils.chown(path, user, group)

    else:  # update
        changed = False

        if touch:
            changed = True
            yield StringCommand("touch", QuoteString(path))

        # Check mode
        if mode and (not info or info["mode"] != mode):
            yield file_utils.chmod(path, mode)
            changed = True

        # Check user/group
        if any(_get_ownership_changes(info, user, group)):
            yield file_utils.chown(path, user, group)
            changed = True

        if not changed:
            host.noop(f"file {path} already exists")


def _directory_chmod_mode(current_mode: int | str | None, mode: int | str) -> int | str:
    """
    GNU chmod keeps a directory's setuid and setgid bits when given a numeric
    mode such as ``755``; only an extra leading zero (``00755``) clears them.
    So when the directory has either bit and the wanted numeric mode has
    neither, write the mode that way, or the bits stay and every run changes
    the directory again. Other chmods (BSD, busybox) read ``00755`` as ``755``.
    """

    special_bits = 6  # setuid (4) and setgid (2): the thousands digit
    if (
        isinstance(current_mode, int)
        and isinstance(mode, int)
        and (current_mode // 1000) & special_bits
        and not (mode // 1000) & special_bits
    ):
        return f"0{mode:04d}"
    return mode


@operation()
def directory(
    path: str,
    present=True,
    user: str | int | None = None,
    group: str | int | None = None,
    mode: int | str | None = None,
    recursive=False,
    force=False,
    force_backup=True,
    force_backup_dir: str | None = None,
    _no_check_owner_mode=False,
    _no_fail_on_link=False,
):
    """
    Add/remove/update directories.

    + path: path of the remote folder
    + present: whether the folder should exist
    + user: username or UID to own the folder
    + group: group name or GID to own the folder
    + mode: permissions of the folder
    + recursive: recursively apply user/group/mode
    + force: if the target exists and is not a file, move or remove it and continue
    + force_backup: set to ``False`` to remove any existing non-file when ``force=True``
    + force_backup_dir: directory to move any backup to when ``force=True``

    ``recursive``:
        Mode is only applied recursively if the base directory mode does not match
        the specified value.  User and group are both applied recursively if the
        base directory does not match either one; otherwise they are unchanged for
        the whole tree.

    **Examples:**

    .. code:: python

        files.directory(
            name="Ensure the /tmp/dir_that_we_want_removed is removed",
            path="/tmp/dir_that_we_want_removed",
            present=False,
        )

        files.directory(
            name="Ensure /web exists",
            path="/web",
            user="myweb",
            group="myweb",
            mode="750",
        )

        # Multiple directories
        for dir in ["/netboot/tftp", "/netboot/nfs"]:
            files.directory(
                name="Ensure the directory `{}` exists".format(dir),
                path=dir,
            )
    """

    path = _validate_path(path)

    mode = ensure_mode_int(mode)
    info = host.get_fact(Directory, path=path)

    if info is False:  # not a directory
        if _no_fail_on_link and host.get_fact(Link, path=path):
            host.noop(f"directory {path} already exists (as a link)")
            return
        yield from _raise_or_remove_invalid_path(
            "directory",
            path,
            force,
            force_backup,
            force_backup_dir,
        )
        info = None

    if not present:
        if info:
            yield StringCommand("rm", "-rf", QuoteString(path))
        else:
            host.noop("directory {0} does not exist")
        return

    if info is None:  # create
        yield StringCommand("mkdir", "-p", QuoteString(path))
        if mode:
            yield file_utils.chmod(path, mode, recursive=recursive)
        if user is not None or group is not None:
            yield file_utils.chown(path, user, group, recursive=recursive)

    else:  # update
        if _no_check_owner_mode:
            return

        # Skip a symbolic mode (eg "g+w") that wouldn't change the directory. Not
        # when recursive, as files inside could still need it.
        if (
            not recursive
            and isinstance(mode, str)
            and apply_symbolic_mode(info["mode"], mode) == info["mode"]
        ):
            mode = None

        changed = False

        if mode and (not info or info["mode"] != mode):
            yield file_utils.chmod(
                path,
                _directory_chmod_mode(info["mode"], mode),
                recursive=recursive,
            )
            changed = True

        if any(_get_ownership_changes(info, user, group)):
            yield file_utils.chown(path, user, group, recursive=recursive)
            changed = True

        if not changed:
            host.noop(f"directory {path} already exists")


@operation()
def flags(path: str, flags: list[str] | None = None, present=True):
    """
    Set/clear file flags.

    + path: path of the remote folder
    + flags: a list of the file flags to be set or cleared
    + present: whether the flags should be set or cleared

    **Examples:**

    .. code:: python

        files.flags(
            name="Ensure ~/Library is visible in the GUI",
            path="~/Library",
            flags="hidden",
            present=False
        )

        files.directory(
            name="Ensure no one can change these files",
            path="/something/very/important",
            flags=["uchg", "schg"],
            present=True,
            _sudo=True
        )
    """
    flags = flags or []
    if not isinstance(flags, list):
        flags = [flags]

    if len(flags) == 0:
        host.noop(f"no changes requested to flags for '{path}'")
    else:
        current_set = set(host.get_fact(Flags, path=path))
        to_change = list(set(flags) - current_set) if present else list(current_set & set(flags))

        if len(to_change) > 0:
            prefix = "" if present else "no"
            new_flags = ",".join([prefix + flag for flag in sorted(to_change)])
            yield StringCommand("chflags", new_flags, QuoteString(path))
        else:
            host.noop(
                f"'{path}' already has '{','.join(flags)}' {'set' if present else 'clear'}",
            )


@operation()
def block(
    path: str,
    content: str | list[str] | None = None,
    present=True,
    line: str | None = None,
    backup: bool | str | None = False,
    escape_regex_characters=False,
    try_prevent_shell_expansion=False,
    before=False,
    after=False,
    marker: str | None = None,
    begin: str | None = None,
    end: str | None = None,
    preserve_meta: bool = True,
):
    """
    Ensure content, surrounded by the appropriate markers, is present (or not) in the file.

    + path: target remote file
    + content: what should be present in the file (between markers).
    + present: whether the content should be present in the file
    + before: should the content be added before ``line`` if it doesn't exist
    + after: should the content be added after ``line`` if it doesn't exist
    + line: regex before or after which the content should be added if it doesn't exist.
    + backup: whether to backup the file (see ``files.line``). Default False.
    + escape_regex_characters: whether to escape regex characters from the matching line
    + try_prevent_shell_expansion: deprecated and ignored; ``content`` is always written
      literally (no shell expansion) and is safely shell-quoted
    + marker: the base string used to mark the text.  Default is ``# {mark} PYINFRA BLOCK``
    + begin: the value for ``{mark}`` in the marker before the content. Default is ``BEGIN``
    + end: the value for ``{mark}`` in the marker after the content. Default is ``END``
    + preserve_meta: whether to restore the file's owner, group and mode after rewriting it.
      Default ``True`` (today's behaviour on an existing file). Set to ``False`` on a host
      where the executing user may not ``chown`` the target. Has no effect when the file does
      not yet exist: there is nothing to restore in that case either way. When ``False`` on an
      existing file, the rewrite replaces the file rather than editing it in place, so the file
      is left with the temporary file's mode (``0600``) and the executing user's ownership
      instead of its original owner, group and mode.

    Content appended if ``line`` not found in the file
        If ``content`` is not in the file but is required (``present=True``) and ``line`` is not
        found in the file, ``content`` (surrounded by markers) will be appended to the file.  The
        file is created if necessary.

    Content prepended or appended if ``line`` not specified
        If ``content`` is not in the file but is required and ``line`` was not provided the content
        will either be  prepended to the file (if both ``before`` and ``after``
        are ``True``) or appended to the file (if both are ``False``).

    If the file is created, it is created with the default umask; otherwise the umask is preserved
    as is the owner.

    Removal ignores ``content`` and ``line``

    ``content`` is written to the file verbatim. It is shell-quoted before being passed to
    ``awk``, so shell metacharacters (``$(...)``, quotes, backticks) are kept literal and never
    expanded on the remote host.

    **Examples:**

    .. code:: python

        # add entry to /etc/host
        files.block(
            name="add IP address for red server",
            path="/etc/hosts",
            content="10.0.0.1 mars-one",
            before=True,
            line=".*localhost",
        )

        # have two entries in /etc/host
        files.block(
            name="add IP address for red server",
            path="/etc/hosts",
            content="10.0.0.1 mars-one\\n10.0.0.2 mars-two",
            before=True,
            line=".*localhost",
        )

        # remove marked entry from /etc/hosts
        files.block(
            name="remove all 10.* addresses from /etc/hosts",
            path="/etc/hosts",
            present=False
        )

        # add out of date warning to web page
        files.block(
            name="add out of date warning to web page",
            path="/var/www/html/something.html",
            content= "<p>Warning: this page is out of date.</p>",
            line=".*<body>.*",
            after=True
            marker="<!-- {mark} PYINFRA BLOCK -->",
        )

        # put complex alias into .zshrc (written literally, no shell expansion)
        files.block(
            path="/home/user/.zshrc",
            content="eval $(thef -a)",
            marker="## {mark} ALIASES ##"
        )
    """

    logger.warning("The `files.block` operation is currently in beta!")

    mark_1 = (marker or MARKER_DEFAULT).format(mark=begin or MARKER_BEGIN_DEFAULT)
    mark_2 = (marker or MARKER_DEFAULT).format(mark=end or MARKER_END_DEFAULT)

    current = host.get_fact(Block, path=path, marker=marker, begin=begin, end=end)
    cmd = None

    # Use _temp_dir global argument if provided, otherwise fall back to config
    tmp_dir = None
    if host.current_op_global_arguments:
        tmp_dir = host.current_op_global_arguments.get("_temp_dir")
    if not tmp_dir:
        tmp_dir = host.get_temp_dir_config()

    # standard awk doesn't have an "in-place edit" option so we write to a tempfile and
    # if edits were successful move to dest i.e. we do: <out_prep> ... do some work ... <real_out>
    q_path = QuoteString(path)
    # Nothing to restore when the file doesn't exist yet (there is no prior owner, group or
    # mode to preserve), and preserve_meta lets the caller decline the restore even when the
    # file does exist, for hosts where the executing user may not chown the target.
    restore_meta = preserve_meta and current is not None
    mode_get = (
        (
            'MODE="$(stat -c %a',
            q_path,
            "2>/dev/null || stat -f %Lp",
            q_path,
            '2>/dev/null)" &&',
        )
        if restore_meta
        else ""
    )
    owner_get = (
        (
            'OWNER="$(stat -c "%u:%g"',
            q_path,
            '2>/dev/null || stat -f "%u:%g"',
            q_path,
            '2>/dev/null || echo $(id -un):$(id -gn))" &&',
        )
        if restore_meta
        else ""
    )
    out_prep = StringCommand(
        StringCommand(
            'OUT="$(TMPDIR=',
            QuoteString(tmp_dir),
            ' mktemp -t pyinfra.XXXXXX)" && ',
            _separator="",
        ),
        *mode_get,
        *owner_get,
    )

    meta_restore = (
        (' && chown "$OWNER"', q_path, ' && chmod "$MODE"', q_path) if restore_meta else ()
    )
    real_out = StringCommand(' && mv "$OUT"', q_path, *meta_restore)

    backup_extension = get_backup_extension(backup)
    if backup_extension and (current is not None):  # can't back up something that doesn't exist
        out_prep = StringCommand(
            "cp",
            q_path,
            QuoteString(f"{path}.{backup_extension}"),
            "&&",
            out_prep,
        )

    current = host.get_fact(Block, path=path, marker=marker, begin=begin, end=end)
    # None means file didn't exist, empty list means marker was not found
    cmd = None
    if present:
        if not content:
            raise OperationValueError("'content' must be supplied when 'present' == True")
        if line:
            if before == after:
                raise OperationValueError(
                    "only one of 'before' or 'after' used when 'line` is specified"
                )
        elif before != after:
            raise OperationValueError(
                "'line' must be supplied or 'before' and 'after' must be equal"
            )
        if isinstance(content, str):
            # convert string to list of lines
            content = content.split("\n")

        block_with_markers = "\n".join([mark_1, *content, mark_2])
        block_content = "\n".join(content)

        if (current is None) or ((current == []) and (before == after)):
            # a) no file or b) file but no markers and we're adding at start or end.
            # here = hex(random.randint(0, 2147483647)) # not used as not testable
            here = "PYINFRAHERE"
            # a line equal to the delimiter would end the heredoc early
            while here in block_with_markers.split("\n"):
                here += "_"
            original = q_path if current is not None else QuoteString("/dev/null")
            cmd = StringCommand(
                out_prep,
                "(",
                "awk '{{print}}'",
                original if not before else " - ",
                original if before else " - ",
                '> "$OUT"',
                f"<<'{here}'\n{block_with_markers}\n{here}\n",
                ")",
                real_out,
            )
        elif current == []:  # markers not found and have a pattern to match (not start or end)
            if not isinstance(line, str):
                raise OperationTypeError("'line' must be a regex or a string")
            # escape each "/" that isn't already, as it would end the awk regex
            regex = re.sub(
                r"(\\.)|/",
                lambda match: match[1] or r"\/",
                adjust_regex(line, escape_regex_characters),
            )
            print_before = "{ print }" if before else ""
            print_after = "{ print }" if after else ""
            prog = (
                'BEGIN {x=ARGV[2]; ARGV[2]=""} '
                f"{print_after} f!=1 && /{regex}/ {{ print x; f=1}} "
                f"END {{if (f==0) print x }} {print_before}"
            )
            cmd = StringCommand(
                out_prep,
                "awk",
                QuoteString(prog),
                q_path,
                QuoteString(block_with_markers),
                '> "$OUT"',
                real_out,
            )
        else:
            if (len(current) != len(content)) or (
                not all(lines[0] == lines[1] for lines in zip(content, current, strict=True))
            ):  # marked_block found but text is different
                prog = (
                    "awk 'BEGIN {f=1; x=ARGV[2]; s=ARGV[3]; e=ARGV[4]; "
                    'ARGV[2]=ARGV[3]=ARGV[4]=""} '
                    "index($0, s) {print; print x; f=0} index($0, e) {print; f=1; next} f'"
                )
                cmd = StringCommand(
                    out_prep,
                    prog,
                    q_path,
                    QuoteString(block_content),
                    QuoteString(mark_1),
                    QuoteString(mark_2),
                    '> "$OUT"',
                    real_out,
                )
            else:
                host.noop("content already present")

        if cmd:
            yield cmd
    else:  # remove the marked_block
        if content:
            logger.warning("'content' ignored when removing a marked_block")
        if current is None:
            host.noop("no remove required: file did not exist")
        elif current == []:
            host.noop("no remove required: markers not found")
        else:
            prog = (
                'awk \'BEGIN {s=ARGV[2]; e=ARGV[3]; ARGV[2]=ARGV[3]=""} '
                "index($0, s), index($0, e) {next} 1'"
            )
            yield StringCommand(
                out_prep,
                prog,
                q_path,
                QuoteString(mark_1),
                QuoteString(mark_2),
                '> "$OUT"',
                real_out,
            )


_TAR_FORMATS = {
    ".tar": ["-x"],
    ".tar.gz": ["-xz"],
    ".tgz": ["-xz"],
    ".tar.bz2": ["-xj"],
    ".tbz2": ["-xj"],
    ".tar.xz": ["-xJ"],
    ".txz": ["-xJ"],
    ".tar.zst": ["-x", "--zstd"],
}
_ZIP_FORMATS = (".zip",)
_GZIP_FORMATS = (".gz",)
_ARCHIVE_EXTENSIONS = tuple(_TAR_FORMATS.keys()) + _ZIP_FORMATS + _GZIP_FORMATS


def _get_archive_format(src: str) -> tuple[str, list[str]] | None:
    lower = src.lower()
    for ext, flags in _TAR_FORMATS.items():
        if lower.endswith(ext):
            return "tar", flags
    for ext in _ZIP_FORMATS:
        if lower.endswith(ext):
            return "unzip", ["-o"]
    # Must come after the tar formats, which include .tar.gz
    for ext in _GZIP_FORMATS:
        if lower.endswith(ext):
            return "gunzip", ["-c"]
    return None


@operation(
    is_idempotent=False,
    idempotent_notice=(
        "This operation will always extract the archive unless the ``creates`` "
        "argument is provided."
    ),
)
def unarchive(
    src: str,
    dest: str,
    remote_src: bool = False,
    creates: str | None = None,
    extra_opts: list[str] | None = None,
    user: str | None = None,
    group: str | None = None,
):
    """
    Extract archive files on the remote system.

    + src: path to the archive file (local or remote depending on ``remote_src``)
    + dest: remote directory to extract into (must exist)
    + remote_src: set to ``True`` if the archive is already on the remote system
    + creates: if this path already exists, the operation is skipped (idempotency)
    + extra_opts: list of additional arguments to pass to the extract command
    + user: user to own the extracted files
    + group: group to own the extracted files

    Supported formats:
        ``.tar``, ``.tar.gz``/``.tgz``, ``.tar.bz2``/``.tbz2``,
        ``.tar.xz``/``.txz``, ``.tar.zst``, ``.zip``, ``.gz``

    A ``.gz`` file holds a single file, which is written to ``dest`` under the archive's name
    without the ``.gz`` suffix. ``user`` and ``group`` then apply to that file only. An existing
    file of that name is replaced only if extraction succeeds.

    **Examples:**

    .. code:: python

        # Extract a remote archive
        files.unarchive(
            name="Extract app tarball",
            src="/tmp/app.tar.gz",
            dest="/opt/app",
            remote_src=True,
        )

        # Upload and extract a local archive
        files.unarchive(
            name="Deploy release",
            src="releases/app-v1.0.tar.gz",
            dest="/opt/app",
            creates="/opt/app/bin/start",
        )
    """

    # Idempotency: skip if creates path already exists
    if creates:
        if host.get_fact(File, path=creates) is not None:
            host.noop(f"archive already extracted ({creates} exists)")
            return

    # Validate destination exists and is a directory
    dest_info = host.get_fact(Directory, path=dest)
    if not dest_info:
        raise OperationError(f"Destination {dest} is not an existing directory")

    archive_format = _get_archive_format(src)
    if archive_format is None:
        raise OperationValueError(
            f"Unsupported archive format for {src}. Supported: {', '.join(_ARCHIVE_EXTENSIONS)}"
        )

    tool, flags = archive_format

    if not remote_src:
        # Upload the local archive to a temp location on the remote
        temp_archive = host.get_temp_filename(src)
        yield FileUploadCommand(src, temp_archive)
        archive_path = temp_archive
    else:
        # Check if the remote archive exists
        archive_info = host.get_fact(File, path=src)
        if archive_info is False:
            raise OperationError(f"Remote archive {src} is not a file")
        elif archive_info is None:
            if state.is_executing:
                raise OperationError(f"Remote archive {src} does not exist")
            logger.info(f"{host.print_prefix}Remote archive {src} does not exist")
        archive_path = src

    extras = list(extra_opts) if extra_opts else []
    extracted_path = dest

    if tool == "tar":
        # tar <flags> <extras> -f <archive> -C <dest>
        # Keep -f adjacent to the archive path so extras never get mistaken for it.
        yield StringCommand(
            tool,
            *flags,
            *extras,
            "-f",
            QuoteString(archive_path),
            "-C",
            QuoteString(dest),
        )
    elif tool == "gunzip":
        # Name the output after src: an uploaded archive has a hashed temp name.
        name = Path(src).name[: -len(".gz")]
        extracted_path = unix_path_join(dest, name)
        temp_path = unix_path_join(dest, f".{name}.pyinfra-tmp")
        # BSD gunzip exits 0 with no output on an unknown option, so an empty result is only
        # kept when extracting without extra_opts succeeds and is empty too.
        plain_extract = StringCommand(tool, *flags, QuoteString(archive_path))
        # One command: with _continue_on_error a separate mv would run after a failed gunzip.
        yield make_formatted_string_command(
            (
                "{extract} > {temp} "
                "&& ( test -s {temp} || ( {plain_extract} > {temp} && test ! -s {temp} ) ) "
                "&& mv {temp} {target} || ( rm -f {temp} ; exit 1 )"
            ),
            extract=StringCommand(tool, *flags, *extras, QuoteString(archive_path)),
            plain_extract=plain_extract,
            temp=QuoteString(temp_path),
            target=QuoteString(extracted_path),
        )
    else:
        # unzip <flags> <extras> <archive> -d <dest>
        yield StringCommand(
            tool,
            *flags,
            *extras,
            QuoteString(archive_path),
            "-d",
            QuoteString(dest),
        )

    # Clean up uploaded temp file
    if not remote_src:
        yield StringCommand("rm", "-f", QuoteString(temp_archive))

    # Set ownership if requested
    if user or group:
        yield file_utils.chown(extracted_path, user, group, recursive=tool != "gunzip")
