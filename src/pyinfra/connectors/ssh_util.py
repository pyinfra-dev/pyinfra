from __future__ import annotations

import glob
import shlex
from collections.abc import Iterator
from contextlib import contextmanager
from getpass import getpass
from os import PathLike
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from asyncssh import (
    KeyEncryptionError,
    KeyImportError,
    SSHCertificate,
    SSHKey,
    read_certificate,
    read_private_key,
)

import pyinfra
from pyinfra.api.exceptions import ConnectError, PyinfraError

if TYPE_CHECKING:
    from pyinfra.api.host import Host
    from pyinfra.api.state import State

KeyWithCertificate = tuple[SSHKey, SSHCertificate | None]
DEFAULT_SSH_CONFIG_FILE = "~/.ssh/config"


def raise_connect_error(host: Host, message, data):
    message = f"{message} ({data})"
    raise ConnectError(message)


def _parse_include(line: str) -> list[str] | None:
    parsed = shlex.shlex(line, posix=True)
    parsed.whitespace_split = True
    parsed.escape = ""
    args = list(parsed)
    if len(args) < 2 or args[0].lower() != "include":
        return None
    return args[1:]


def _expand_ssh_config_file(path: Path, parents: tuple[Path, ...] = ()) -> tuple[list[str], bool]:
    resolved_path = path.resolve()
    if resolved_path in parents:
        raise ConnectError(f"Include loop detected in ssh config file: {path}")

    lines: list[str] = []
    expanded = False
    with path.open(encoding="utf-8") as config_file:
        for line in config_file:
            patterns = _parse_include(line)
            if patterns is None:
                lines.append(line)
                continue

            expanded = True
            for pattern in patterns:
                include_path = Path(pattern).expanduser()
                if not include_path.is_absolute():
                    include_path = path.parent / include_path

                for filename in sorted(glob.iglob(str(include_path))):
                    included_path = Path(filename)
                    if included_path.is_file():
                        included_lines, _ = _expand_ssh_config_file(
                            included_path,
                            (*parents, resolved_path),
                        )
                        lines.extend(included_lines)

    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    return lines, expanded


@contextmanager
def expand_ssh_config(config_paths: Any) -> Iterator[Any]:
    """Expand Include directives while AsyncSSH loads the temporary config files."""

    paths: list[Any]
    if config_paths == ():
        paths = [DEFAULT_SSH_CONFIG_FILE]
    elif isinstance(config_paths, (str, PathLike)):
        paths = [config_paths]
    elif isinstance(config_paths, (list, tuple)) and config_paths:
        paths = list(config_paths)
    else:
        yield config_paths
        return

    expanded_any = False
    with TemporaryDirectory(prefix="pyinfra-ssh-config-") as temp_dir:
        expanded_paths = []
        for index, config_path in enumerate(paths):
            path = Path(config_path).expanduser()
            if not path.is_file():
                expanded_paths.append(config_path)
                continue

            lines, expanded = _expand_ssh_config_file(path)
            if not expanded:
                expanded_paths.append(config_path)
                continue

            expanded_any = True
            expanded_path = Path(temp_dir) / f"config-{index}"
            expanded_path.write_text("".join(lines), encoding="utf-8")
            expanded_paths.append(str(expanded_path))

        if expanded_any:
            yield expanded_paths
        else:
            yield config_paths


def _needs_passphrase(e: KeyImportError) -> bool:
    return "passphrase" in str(e).lower()


def _load_private_key_file(
    filename: str,
    key_filename: str,
    key_password: str,
    allow_prompt: bool = True,
) -> SSHKey:
    try:
        return read_private_key(filename, passphrase=key_password or None)
    except KeyEncryptionError as e:
        raise PyinfraError(f"Incorrect password for private key: {key_filename}") from e
    except KeyImportError as e:
        if not _needs_passphrase(e):
            raise PyinfraError(f"Invalid private key file: {key_filename}") from e

        # If password is not provided, but we're in CLI mode, ask for it. I'm not a
        # huge fan of having CLI specific code in here, but it doesn't really fit
        # anywhere else without duplicating lots of key related code into cli.py.
        if pyinfra.is_cli and allow_prompt:
            key_password = getpass(f"Enter password for private key: {key_filename}: ")

        # No password and no prompt (API mode, or a non-interactive caller)? We can't continue.
        else:
            raise PyinfraError(
                f"Private key file ({key_filename}) is encrypted, set ssh_key_password to "
                "use this key",
            )

    try:
        return read_private_key(filename, passphrase=key_password)
    except (KeyImportError, KeyEncryptionError) as e:
        raise PyinfraError(f"Incorrect password for private key: {key_filename}") from e


def _resolve_key_paths(key_filename: str, cwd: str | None = None) -> list[str]:
    candidates = [str(Path(key_filename).expanduser())]
    if cwd:
        candidates.append(str(Path(cwd) / Path(key_filename).expanduser()))
    return candidates


def load_key_with_certificate(
    key_filename: str,
    key_password: str | None = None,
    certificate_filename: str | None = None,
    cwd: str | None = None,
    allow_prompt: bool = True,
) -> KeyWithCertificate:
    """
    Load a private key from disk along with an OpenSSH certificate when one is
    available, returning ``(key, certificate_or_None)`` ready to pass to asyncssh.

    + key_filename: path to the private key (``~`` is expanded).
    + key_password: passphrase if the key is encrypted, otherwise empty.
    + certificate_filename: explicit certificate path (eg. from an ssh_config
      ``CertificateFile`` directive). When unset, the adjacent
      ``<key>-cert.pub`` is used if present.
    + cwd: optional working directory used to resolve relative key paths.
    + allow_prompt: when False, an encrypted key with no known passphrase raises
      instead of prompting. Prompting is already limited to CLI runs, so API mode
      always raises.
    """

    resolved_path: str | None = None
    key: SSHKey | None = None
    key_file_exists = False

    for candidate in _resolve_key_paths(key_filename, cwd):
        if not Path(candidate).is_file():
            continue
        key_file_exists = True
        key = _load_private_key_file(
            candidate,
            key_filename,
            key_password or "",
            allow_prompt=allow_prompt,
        )
        resolved_path = candidate
        break

    if key is None or resolved_path is None:
        if not key_file_exists:
            raise PyinfraError(f"No such private key file: {key_filename}")
        raise PyinfraError(f"Invalid private key file: {key_filename}")

    # OpenSSH certificate name (eg. ``id_ed25519-cert.pub``):
    # https://github.com/openssh/openssh-portable/blob/049297de975b92adcc2db77e3fb7046c0e3c695d/ssh-keygen.c#L2453  # noqa: E501
    # Anchor the implicit search on the path the key actually loaded from so
    # ``~/...`` and other relative inputs resolve consistently.
    certificate: SSHCertificate | None = None
    if certificate_filename is not None:
        expanded_cert = str(Path(certificate_filename).expanduser())
        if Path(expanded_cert).is_file():
            certificate = read_certificate(expanded_cert)
    else:
        implicit_cert = f"{resolved_path}-cert.pub"
        if Path(implicit_cert).is_file():
            certificate = read_certificate(implicit_cert)

    return key, certificate


def get_private_key(state: State, key_filename: str, key_password: str) -> KeyWithCertificate:
    if key_filename in state.private_keys:
        return state.private_keys[key_filename]

    key = load_key_with_certificate(
        key_filename=key_filename,
        key_password=key_password,
        cwd=state.cwd,
    )

    state.private_keys[key_filename] = key
    return key
