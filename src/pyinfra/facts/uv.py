"""
Present information provided by ``uv``:
    + available and installed versions of Python
    + the version of Python a request such as ``3.13`` or a path resolves to
    + installed Python packages and their versions
    + where the installed versions of Python are stored
    + where `tools are installed`
    + version of ``uv`` available
    + whether a project's environment matches its lockfile


See https://docs.astral.sh/uv/ for details of ``uv``
"""

import json
import re
from collections.abc import Iterable
from operator import itemgetter
from typing import cast

from typing_extensions import override

from pyinfra import logger
from pyinfra.api import QuoteString, StringCommand
from pyinfra.api.facts import FactBase
from pyinfra.facts.util.packaging import PackageVersionDict
from pyinfra.facts.util.python import parse_python_version

UV_CMD = "uv"
MANAGED_PYTHON = "--managed-python"
ONLY_INSTALLED = "--only-installed"
UV_VERSION_MATCHER = re.compile(r"^uv\s+(?P<version>\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)(?:\s|$)")
UV_SUPPORTED_SHELLS = ("bash", "csh", "fish", "ksh", "zsh")
IN_SYNC_MARKER = "in_sync"

_UV_SHELL_CHECK_AWK = " ".join(
    line.strip()
    for line in r"""
        BEGIN { dq=sprintf("%c",34); sq=sprintf("%c",39) }
        function trim(s) { sub(/^[[:space:]]+/, "", s); sub(/[[:space:]]+$/, "", s); return s }
        function first_token(s, q, rest, pos) {
            s=trim(s);
            if (s=="") return "";
            q=substr(s,1,1);
            if (q==dq || q==sq) {
                rest=substr(s,2);
                pos=index(rest,q);
                if (pos==0) return "";
                return substr(rest,1,pos-1)
            }
            sub(/[[:space:];&#].*$/, "", s);
            return s
        }
        function normalize(p) {
            if (p=="~" || substr(p,1,2)=="~/") return home substr(p,2);
            if (p=="$HOME" || substr(p,1,6)=="$HOME/") return home substr(p,6);
            if (p=="${HOME}" || substr(p,1,8)=="${HOME}/") return home substr(p,8);
            return p
        }
        function path_matches(v, p, n) {
            n=length(v);
            if (n>8 && substr(v,n-7)==":${PATH}") p=substr(v,1,n-8);
            else if (n>6 && substr(v,n-5)==":$PATH") p=substr(v,1,n-6);
            else return 0;
            return normalize(p)==bin
        }
        {
            line=trim($0);
            if (line=="" || substr(line,1,1)=="#") next;
            if (kind=="fish") {
                if (line ~ /^source[[:space:]]+/) {
                    rest=line;
                    sub(/^source[[:space:]]+/, "", rest);
                    p=normalize(first_token(rest));
                    if (p==bin "/env.fish" || p==bin "/env") { found=1; exit }
                } else if (line ~ /^fish_add_path[[:space:]]+/) {
                    rest=line;
                    sub(/^fish_add_path[[:space:]]+/, "", rest);
                    while (rest ~ /^[[:space:]]*-/) {
                        sub(/^[[:space:]]*-[^[:space:]]+[[:space:]]*/, "", rest);
                    }
                    if (normalize(first_token(rest))==bin) { found=1; exit }
                }
            } else if (kind=="csh") {
                if (line ~ /^source[[:space:]]+/) {
                    rest=line;
                    sub(/^source[[:space:]]+/, "", rest);
                    p=normalize(first_token(rest));
                    if (p==bin "/env" || p==bin "/env.fish") { found=1; exit }
                } else if (line ~ /^setenv[[:space:]]+PATH[[:space:]]+/) {
                    rest=line;
                    sub(/^setenv[[:space:]]+PATH[[:space:]]+/, "", rest);
                    if (path_matches(first_token(rest))) { found=1; exit }
                }
            } else {
                if (line ~ /^(\.|source)[[:space:]]+/) {
                    rest=line;
                    sub(/^(\.|source)[[:space:]]+/, "", rest);
                    p=normalize(first_token(rest));
                    if (p==bin "/env" || p==bin "/env.fish") { found=1; exit }
                } else if (line ~ /^export[[:space:]]+PATH[[:space:]]*=/) {
                    rest=line;
                    sub(/^export[[:space:]]+PATH[[:space:]]*=/, "", rest);
                    if (path_matches(first_token(rest))) { found=1; exit }
                }
            }
        }
        END { exit(found ? 0 : 1) }
    """.splitlines()
    if line.strip()
)


def process_json(command: str, output: Iterable[str], key: str, value: str) -> PackageVersionDict:
    try:
        info = json.loads("\n".join(output))
    except json.decoder.JSONDecodeError:
        logger.warning(f"{command} json load failed, output was: '{output}")
        info = []
    if not isinstance(info, list):
        logger.warning(f"{command} produced unexpected output: '{output}")
        info = []

    result: PackageVersionDict = {}
    for item in sorted(info, key=itemgetter(key)):
        result.setdefault(item[key], set()).add(item[value])
    return result


class UvPipPackages(FactBase[PackageVersionDict]):
    """
    Provides the installed Python packages and their version.

    **Example:**

    .. code:: python

        {
            "requests": ["2.32.5"],
        }
    """

    @override
    @staticmethod
    def default() -> PackageVersionDict:
        return cast("PackageVersionDict", {})

    @override
    def requires_command(self, *args, **kwargs) -> str | None:
        return UV_CMD

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} pip list --format json"

    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        return process_json(str(self.command()), output, "name", "version")


class UvAvailablePythonsByImplementation(FactBase[PackageVersionDict]):
    """
    Provides the implementation(s) of Python available for installation along with the versions(s)
    of the implementation(s).

        + is_managed: if set, only list Python implementations managed by `uv`. Default True

    **Example:**

    .. code:: python

        {
            "cpython-3.13.4-macos-aarch64-none": ["3.13.4"]
        }
    """

    are_installed = False

    @override
    @staticmethod
    def default() -> PackageVersionDict:
        return cast("PackageVersionDict", {})

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self, is_managed: bool = True) -> StringCommand | str:
        managed = MANAGED_PYTHON if is_managed else ""
        installed = ONLY_INSTALLED if self.are_installed else ""
        self.cmd = f"{UV_CMD} python list {managed} {installed} --output-format=json"
        return self.cmd

    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        return process_json(str(self.cmd), output, "key", "version")


class UvAvailablePythonsByVersion(UvAvailablePythonsByImplementation):
    """
    Provides the version(s) of Python available for installation along with the implementation(s)
    of the version(s).

        + is_managed: if set, only list Python implementations managed by `uv`. Default True

    **Example:**

    .. code:: python

        {
            "3.13.4": ["cpython-3.13.4-macos-aarch64-none"]
        }
    """

    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        return process_json(str(self.cmd), output, "version", "key")


class UvInstalledPythonsByImplementation(UvAvailablePythonsByImplementation):
    """
    Provides the installed implementation(s) of Python along with the versions(s) of
    the implementation(s).

        + is_managed: if set, only list Python implementations managed by `uv`. Default True

    **Example:**

    .. code:: python

        {
            "cpython-3.13.4-macos-aarch64-none": ["3.13.4"]
        }
    """

    are_installed = True

    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        return process_json(str(self.cmd), output, "key", "version")


class UvInstalledPythonsByVersion(UvInstalledPythonsByImplementation):
    """
    Provides the installed versions of Python along with the implementation(s) of
    the version(s).

        + is_managed: if set, only list Python versions managed by `uv`. Default True

    **Example:**

    .. code:: python

        {
            "3.13.4": ["cpython-3.13.4-macos-aarch64-none"]
        }
    """

    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        return process_json(str(self.cmd), output, "version", "key")


class UvPythonDir(FactBase[str]):
    """
    Provides the directory in which uv installs Python implementations.

    **Example:**

    .. code:: python

        /home/someone/.local/share/uv/python
    """

    @override
    @staticmethod
    def default() -> str:
        return ""

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} python dir 2>/dev/null"

    @override
    def process(self, output: Iterable[str]) -> str:
        output_iter = iter(output)
        if ((result := next(output_iter, None)) is not None) and (next(output_iter, None) is None):
            return result

        logger.warning(f"ignoring unexpected output from {self.command()}: '{output}'")
        return ""


class UvToolDir(UvPythonDir):
    """
    Provides the directory in which uv installs tools.

    **Example:**

    .. code:: python

        /home/someone/.local/share/uv/tools
    """

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} tool dir 2>/dev/null"


class UvToolBinDir(UvPythonDir):
    """
    Provides the directory in which uv installs tool executables.

    **Example:**

    .. code:: python

        /home/someone/.local/bin
    """

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} tool dir --bin 2>/dev/null"


class UvShell(FactBase[str]):
    """
    Provides the basename of the shell in ``$SHELL``.

    **Example:**

    .. code:: python

        bash
    """

    @override
    @staticmethod
    def default() -> str:
        return ""

    @override
    def command(self) -> StringCommand | str:
        return "printf '%s\\n' \"${SHELL##*/}\""

    @override
    def process(self, output: list[str]) -> str:
        if not output:
            return self.default()
        return output[0].strip()


class UvToolShellConfigured(FactBase[bool]):
    """
    Returns whether uv's tool executable directory is already configured in the
    shell startup files.

    + bin_dir: the tool executable directory, as printed by ``uv tool dir --bin``

    Checks the startup files for the current shell (Bash, Zsh, Fish, Csh, Ksh or
    POSIX sh) for the PATH entry written by ``uv tool update-shell``, including
    equivalent ``$HOME``/``~`` paths and indirect entries such as
    ``. "$HOME/.local/bin/env"``. A pyinfra SSH session is non-interactive and
    does not source these files, so its ``PATH`` never reflects a change made by
    ``uv tool update-shell``.
    """

    @override
    @staticmethod
    def default() -> bool:
        return False

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self, bin_dir: str) -> StringCommand:
        bin_dir_assignment = StringCommand("bin_dir=", QuoteString(bin_dir), ";", _separator="")
        check_file = (
            f'check_file() {{ [ -f "$1" ] || return 1; '
            f'awk -v bin="$bin_dir" -v home="$HOME" -v kind="$2" '
            f"'{_UV_SHELL_CHECK_AWK}' \"$1\"; }};"
        )
        return StringCommand(
            "shell=${SHELL##*/}; ok=0;",
            bin_dir_assignment,
            check_file,
            'if [ "$shell" = "bash" ]; then',
            'profile="$HOME/.bash_profile";',
            'if [ ! -f "$profile" ] && [ -f "$HOME/.bash_login" ]; then '
            'profile="$HOME/.bash_login"; fi;',
            'if [ ! -f "$profile" ] && [ -f "$HOME/.profile" ]; then profile="$HOME/.profile"; fi;',
            'if check_file "$HOME/.bashrc" posix && check_file "$profile" posix; then ok=1; fi;',
            'elif [ "$shell" = "zsh" ]; then',
            'if check_file "${ZDOTDIR:-$HOME}/.zshenv" posix; then ok=1; fi;',
            'elif [ "$shell" = "fish" ]; then',
            'if check_file "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish" fish; then ok=1; '
            'else for f in "${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d"/*.fish; do '
            'if [ -f "$f" ] && check_file "$f" fish; then ok=1; break; fi; done; fi;',
            'elif [ "$shell" = "csh" ]; then',
            'if check_file "$HOME/.cshrc" csh && check_file "$HOME/.login" csh; then ok=1; fi;',
            'elif [ "$shell" = "ksh" ]; then',
            'if check_file "$HOME/.profile" posix && check_file "$HOME/.kshrc" posix; then ok=1; fi;',
            'elif [ "$shell" = "sh" ] || [ "$shell" = "ash" ] || [ "$shell" = "dash" ]; then',
            'if check_file "$HOME/.profile" posix; then ok=1; fi;',
            "fi;",
            'if [ "$ok" -eq 1 ]; then echo configured; else echo not_configured; fi',
        )

    @override
    def process(self, output: list[str]) -> bool:
        if not output:
            return self.default()
        return output[0].strip() == "configured"


class UvTools(FactBase[PackageVersionDict]):
    """
    Provides the tool(s) currently installed along with their version(s).

    **Example:**

    .. code:: python

        {
            "pyinfra": "3.4.1"
        }
    """

    # the output is in line pairs:
    #   pyinfra v3.4.1
    #   - pyinfra

    @override
    @staticmethod
    def default() -> PackageVersionDict:
        return cast("PackageVersionDict", {})

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} tool list 2>/dev/null"

    # TODO - use JSON when available (https://github.com/astral-sh/uv/issues/10219)
    @override
    def process(self, output: Iterable[str]) -> PackageVersionDict:
        result = {}
        for line in output:
            if line.startswith("- "):
                continue  # skip the names of the commands that have been added
            if len(pieces := line.split(" ")) > 1:
                result[pieces[0]] = {pieces[1].removeprefix("v")}
            else:
                logger.warning(f"ignoring unexpected output from {self.command()}: {line}")
        return result


class UvToolEntrypoints(FactBase[dict[str, set[str]]]):
    """
    Provides the executable(s) each installed tool installs.

    **Example:**

    .. code:: python

        {
            "pyinfra": ["pyinfra"]
        }
    """

    @override
    @staticmethod
    def default() -> dict[str, set[str]]:
        return cast("dict[str, set[str]]", {})

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self) -> StringCommand | str:
        return f"{UV_CMD} tool list 2>/dev/null"

    @override
    def process(self, output: Iterable[str]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        current = ""
        for line in output:
            if line.startswith("- "):
                if current:
                    result[current].add(line[2:])
            elif len(pieces := line.split(" ")) > 1:
                current = pieces[0]
                result[current] = set()
            else:
                logger.warning(f"ignoring unexpected output from {self.command()}: {line}")
        return result


class UvVersion(FactBase[str]):
    """
    Provides the raw output of ``uv --version``, including any build or packaging metadata.

    **Example:**

    .. code:: python

        uv 0.8.5 (Homebrew 2025-08-05)
    """

    @override
    @staticmethod
    def default() -> str:
        return ""

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self) -> str | StringCommand:
        return f"{UV_CMD} --version"

    @override
    def process(self, output: Iterable[str]) -> str:
        output_iter = iter(output)
        if ((result := next(output_iter, None)) is not None) and (next(output_iter, None) is None):
            return result
        logger.warning(f"ignoring unexpected output from '{self.command()}': '{output}'")
        return ""


class UvSemanticVersion(FactBase[str]):
    """
    Provides the semantic version of uv installed as a string, extracted from ``uv --version``.

    **Example:**

    .. code:: python

        "0.8.5"
    """

    @override
    @staticmethod
    def default() -> str:
        return ""

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self) -> str | StringCommand:
        return f"{UV_CMD} --version"

    @override
    def process(self, output: Iterable[str]) -> str:
        output_iter = iter(output)
        if (
            (result := next(output_iter, None)) is not None
            and (next(output_iter, None) is None)
            and (match := UV_VERSION_MATCHER.match(result)) is not None
        ):
            return match.group("version")
        logger.warning(f"ignoring unexpected output from '{self.command()}': '{output}'")
        return ""


class UvPythonVersion(FactBase[tuple[int, int, int] | None]):
    """
    Provides the version of the Python interpreter ``uv`` resolves a `Python request`_ to, as a
    ``(major, minor, micro)`` tuple, or ``None`` when no interpreter matches. Virtual environments
    are skipped unless the request is a path into one.

    + request: a version such as ``3.13``, an executable name or a path. Default: the
      interpreter uv would use when none is requested

    .. _Python request: https://docs.astral.sh/uv/concepts/python-versions/#requesting-a-version

    **Example:**

    .. code:: python

        (3, 13, 4)
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self, request: str | None = None) -> StringCommand:
        cmd: list[str | QuoteString] = [UV_CMD, "python", "find", "--system", "--show-version"]
        if request is not None:
            cmd.append(QuoteString(request))
        cmd.append("|| true")
        return StringCommand(*cmd)

    @override
    def process(self, output: list[str]) -> tuple[int, int, int] | None:
        return parse_python_version(output)


class UvProjectInSync(FactBase[bool]):
    """
    Returns whether ``uv sync`` would leave a project as it is, as reported by
    ``uv sync --check``.

    + directory: the project directory
    + args: the arguments of the ``uv sync`` to check, eg ``["--extra", "cpu", "--frozen"]``.
      Default None

    A check that fails for any other reason counts as out of sync too: no project or
    interpreter, or a uv older than 0.6.10, which has no ``--check``. Without ``--locked``
    or ``--frozen`` in ``args``, a ``uv.lock`` that is missing or would be rewritten does not
    count as out of sync as long as the environment stays the same.
    """

    @override
    @staticmethod
    def default() -> bool:
        return False

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return UV_CMD

    @override
    def command(self, directory: str, args: list[str] | None = None) -> StringCommand:
        return StringCommand(
            "if",
            UV_CMD,
            "sync",
            "--check",
            "--directory",
            QuoteString(directory),
            *(QuoteString(arg) for arg in args or []),
            ">/dev/null 2>&1;",
            "then",
            f"echo {IN_SYNC_MARKER};",
            "else",
            "echo out_of_sync;",
            "fi",
        )

    @override
    def process(self, output: list[str]) -> bool:
        if not output:
            return self.default()
        return output[0].strip() == IN_SYNC_MARKER
