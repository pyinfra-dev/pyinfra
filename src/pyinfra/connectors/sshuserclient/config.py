"""
This file as originally part of the "sshuserclient" pypi package. The GitHub
source has now vanished (https://github.com/tobald/sshuserclient).
"""

import glob
import re
import shlex
from os import environ, path
from pathlib import Path

import paramiko.config
from gevent.subprocess import CalledProcessError, check_call
from paramiko import SSHConfig as ParamikoSSHConfig
from typing_extensions import override

from pyinfra import logger

SETTINGS_REGEX = re.compile(r"(\w+)(?:\s*=\s*|\s+)(.+)")


class FakeInvokeResult:
    ok = False


class FakeInvoke:
    @staticmethod
    def run(cmd, *args, **kwargs):
        result = FakeInvokeResult()

        cmd = [environ.get("SHELL", "/bin/sh"), "-c", cmd]

        try:
            try:
                code = check_call(cmd)
            except CalledProcessError as e:
                code = e.returncode
            result.ok = code == 0
        except Exception as e:
            logger.warning(
                (f"pyinfra encountered an error loading SSH config match exec {cmd}: {e}"),
            )

        return result


paramiko.config.invoke = FakeInvoke  # type: ignore


def _strip_inline_comment(line):
    """Strip inline comments from SSH config lines, respecting quoted strings"""
    in_quote = False
    quote_char = None
    for i, char in enumerate(line):
        if char in ('"', "'") and not in_quote:
            in_quote = True
            quote_char = char
        elif char == quote_char and in_quote:
            in_quote = False
            quote_char = None
        elif char == "#" and not in_quote and i > 0 and line[i - 1] in (" ", "\t"):
            return line[:i].rstrip()
    return line


def _expand_include_statements(file_obj, parsed_files=None):
    parsed_lines = []

    for line in file_obj.readlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue

        line = _strip_inline_comment(line)

        match = re.match(SETTINGS_REGEX, line)
        if not match:
            parsed_lines.append(line)
            continue

        key = match.group(1).lower()
        value = match.group(2)

        if key != "include":
            parsed_lines.append(line)
            continue

        if parsed_files is None:
            parsed_files = []

        includes = shlex.shlex(value, posix=True)
        includes.whitespace_split = True
        includes.commenters = ""  # Inline comments were already stripped above.
        includes.escape = ""  # Preserve backslashes in Windows paths.
        for include in includes:
            # The path can be relative to its parent configuration file
            if not path.isabs(include) and not include.startswith("~"):
                folder = path.dirname(file_obj.name)
                include = path.join(folder, include)

            include = path.expanduser(include)

            for filename in sorted(glob.iglob(include)):
                if Path(filename).is_file():
                    if filename in parsed_files:
                        raise Exception(
                            f"Include loop detected in ssh config file: {filename}",
                        )
                    with open(filename, encoding="utf-8") as fd:
                        parsed_lines.extend(
                            _expand_include_statements(fd, [*parsed_files, filename])
                        )

    return parsed_lines


class SSHConfig(ParamikoSSHConfig):
    """
    an SSHConfig that supports includes directives
    https://github.com/paramiko/paramiko/pull/1194
    """

    @override
    def parse(self, file_obj):
        file_obj = _expand_include_statements(file_obj)
        return super().parse(file_obj)
