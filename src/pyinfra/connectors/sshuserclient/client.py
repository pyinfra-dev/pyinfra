"""
This file as originally part of the "sshuserclient" pypi package. The GitHub
source has now vanished (https://github.com/tobald/sshuserclient).
"""

import os
import socket
from base64 import b64decode
from binascii import Error as BinasciiError
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path
from time import time
from typing import Any

from gevent.lock import BoundedSemaphore
from gevent.socket import wait_write
from paramiko import (
    BadHostKeyException,
    HostKeys,
    MissingHostKeyPolicy,
    ProxyCommand,
    ProxyCommandFailure,
    SSHClient as ParamikoClient,
    SSHException,
)
from paramiko.agent import Agent, AgentRequestHandler
from paramiko.hostkeys import HostKeyEntry
from paramiko.message import Message
from paramiko.pkey import PKey, UnknownKeyType
from typing_extensions import Buffer, override

from pyinfra import logger
from pyinfra.api.exceptions import PyinfraError
from pyinfra.api.util import memoize
from pyinfra.connectors.ssh_util import (
    _patch_paramiko_dss_key_value_error,
    _patch_paramiko_sk_key_support,
    load_key_with_certificate,
)

from .config import SSHConfig

HOST_KEYS_LOCK = BoundedSemaphore()

DEFAULT_USER_KNOWN_HOSTS_FILES = ("~/.ssh/known_hosts", "~/.ssh/known_hosts2")
DEFAULT_GLOBAL_KNOWN_HOSTS_FILES = ("/etc/ssh/ssh_known_hosts", "/etc/ssh/ssh_known_hosts2")

CertAuthority = tuple[tuple[str, ...], PKey]
RevokedKey = tuple[tuple[str, ...], PKey]


def _expand_known_hosts_files(value: str) -> tuple[str, ...]:
    filenames = value.split()
    if len(filenames) == 1 and filenames[0].lower() == "none":
        return ()
    return tuple(
        os.path.expanduser(filename) for filename in filenames if filename.lower() != "none"
    )


class _ProxyCommand(ProxyCommand):
    """
    paramiko's ``ProxyCommand.send`` writes to the proxy's stdin once and returns
    ``len(content)`` whatever was written. Under gevent that pipe is non-blocking,
    so once it is full the rest of the packet is silently dropped and the SSH
    stream is corrupted (issue #2146). Write until every byte is sent instead.
    """

    @override
    def send(self, content: Buffer) -> int:
        command = " ".join(self.cmd)
        stdin = self.process.stdin
        if stdin is None:
            raise ProxyCommandFailure(command, "proxy command has no stdin")

        fd = stdin.fileno()
        view = memoryview(content)
        size = len(view)
        try:
            while view:
                try:
                    written = os.write(fd, view)
                except BlockingIOError:
                    wait_write(fd)
                    continue
                view = view[written:]
        except OSError as e:
            raise ProxyCommandFailure(command, e.strerror or str(e))
        return size


class StrictPolicy(MissingHostKeyPolicy):
    @override
    def missing_host_key(self, client, hostname, key):
        _raise_if_host_key_revoked(client, hostname, key)
        if _host_certificate_is_trusted(client, hostname, key):
            return
        _raise_if_host_key_changed(client, hostname, key)

        logger.error("No host key for %s found in known_hosts", hostname)
        raise SSHException(f"StrictPolicy: No host key for {hostname} found in known_hosts")


def append_hostkey(client, hostname: str, key: PKey) -> None:
    """Append hostname to the client's host_keys_file and pin it in memory."""
    with HOST_KEYS_LOCK:
        if client._host_keys_filename is None:
            logger.warning("No host keys filename, not saving key for: %s", hostname)
        else:
            # The paramiko client saves host keys incorrectly whereas the host keys object does
            # this correctly, so use that with the client filename variable.
            # See: https://github.com/paramiko/paramiko/pull/1989
            host_key_entry = HostKeyEntry([hostname], key)
            hk_entry = host_key_entry.to_line()
            if hk_entry is None:
                raise SSHException(f"Append Hostkey: Failed to append hostkey ({host_key_entry})")

            with open(client._host_keys_filename, "a") as host_keys_file:
                host_keys_file.write(hk_entry)

            # Drop memoized stores so the next connection reloads known_hosts from
            # disk, including this key and any external edits.
            cache = getattr(get_host_keys, "cache", None)
            if cache is not None:
                cache.clear()

        host_keys = getattr(client, "_host_keys", None)
        if host_keys is not None:
            host_keys.add(hostname, key.get_name(), key)


class AcceptNewPolicy(MissingHostKeyPolicy):
    @override
    def missing_host_key(self, client, hostname, key):
        _raise_if_host_key_revoked(client, hostname, key)
        if _host_certificate_is_trusted(client, hostname, key):
            return
        _raise_if_host_key_changed(client, hostname, key)

        logger.warning(
            (
                f"No host key for {hostname} found in known_hosts, "
                "accepting & adding to host keys file"
            ),
        )

        append_hostkey(client, hostname, key)
        logger.warning("Added host key for %s to known_hosts", hostname)


class AskPolicy(MissingHostKeyPolicy):
    @override
    def missing_host_key(self, client, hostname, key):
        _raise_if_host_key_revoked(client, hostname, key)
        if _host_certificate_is_trusted(client, hostname, key):
            return
        _raise_if_host_key_changed(client, hostname, key)

        should_continue = input(
            f"No host key for {hostname} found in known_hosts, do you want to continue [y/n] ",
        )
        if should_continue.lower() != "y":
            raise SSHException(
                f"AskPolicy: No host key for {hostname} found in known_hosts",
            )
        append_hostkey(client, hostname, key)
        logger.warning("Added host key for %s to known_hosts", hostname)
        return


class WarningPolicy(MissingHostKeyPolicy):
    @override
    def missing_host_key(self, client, hostname, key):
        _raise_if_host_key_revoked(client, hostname, key)
        _raise_if_host_key_changed(client, hostname, key)
        logger.warning("No host key for %s found in known_hosts", hostname)


def _find_agent_key_for_identity(identity_file: str) -> PKey | None:
    pub_path = Path(f"{Path(identity_file).expanduser()}.pub")
    try:
        with open(pub_path, encoding="utf-8") as f:
            parts = f.readline().split()
        if len(parts) < 2:
            return None
        blob = b64decode(parts[1], validate=True)
    except (OSError, BinasciiError, ValueError):
        return None
    try:
        agent = Agent()
        for agent_key in agent.get_keys():
            if agent_key.asbytes() == blob:
                return agent_key
        agent.close()
    except (SSHException, OSError):
        pass
    return None


def _attach_identity_with_certificate(cfg: dict, host_config: dict) -> None:
    """
    Replace ``cfg["key_filename"]`` with a pre-built ``pkey`` when an ssh_config
    ``IdentityFile`` exists on disk. Honours ``CertificateFile`` directives and
    falls back to the implicit ``<key>-cert.pub`` lookup so OpenSSH-style CA
    auth works without explicit pyinfra ``ssh_key`` configuration (issue #1569).
    Silent fall-through when no identity exists keeps the legacy paramiko
    ``key_filename`` flow for missing or otherwise unloadable files. If the
    identity is encrypted and the SSH agent already holds a matching key, the
    agent key is used instead of loading the file. Otherwise an encrypted
    identity prompts for its passphrase under the CLI and raises in API mode,
    both handled inside :func:`load_key_with_certificate` (issue #1917).
    """

    identity_files = host_config.get("identityfile") or []
    if isinstance(identity_files, str):
        identity_files = [identity_files]

    certificate_files = host_config.get("certificatefile") or []
    if isinstance(certificate_files, str):
        certificate_files = [certificate_files]
    certificate_filename = certificate_files[0] if certificate_files else None

    for identity_file in identity_files:
        expanded = Path(identity_file).expanduser()
        if not expanded.is_file():
            continue
        try:
            cfg["pkey"] = load_key_with_certificate(
                key_filename=identity_file,
                certificate_filename=certificate_filename,
                allow_prompt=False,
            )
        except (PyinfraError, SSHException, OSError) as e:
            logger.debug("Could not load identity %s with certificate: %s", identity_file, e)
        else:
            cfg.pop("key_filename", None)
            return

        agent_key = _find_agent_key_for_identity(identity_file)
        if agent_key is not None:
            cert_filename = certificate_filename
            if cert_filename is None:
                implicit_cert = f"{expanded}-cert.pub"
                if Path(implicit_cert).is_file():
                    cert_filename = implicit_cert
            if cert_filename is not None:
                try:
                    agent_key.load_certificate(str(Path(cert_filename).expanduser()))
                except (OSError, SSHException, ValueError) as e:
                    logger.debug(
                        "Could not attach certificate %s to agent key: %s", cert_filename, e
                    )
            cfg["pkey"] = agent_key
            cfg.pop("key_filename", None)
            return

        try:
            cfg["pkey"] = load_key_with_certificate(
                key_filename=identity_file,
                certificate_filename=certificate_filename,
            )
        except (PyinfraError, SSHException, OSError) as e:
            logger.debug("Could not load identity %s with certificate: %s", identity_file, e)
            continue
        cfg.pop("key_filename", None)
        return


def get_missing_host_key_policy(policy):
    if policy is None or policy == "ask":
        return AskPolicy()
    if policy == "no" or policy == "off":
        return WarningPolicy()
    if policy == "yes":
        return StrictPolicy()
    if policy == "accept-new":
        return AcceptNewPolicy()
    raise SSHException(f"Invalid value StrictHostKeyChecking={policy}")


@memoize
def get_ssh_config(user_config_file=None):
    logger.debug("Loading SSH config: %s", user_config_file)

    if user_config_file is None:
        user_config_file = os.path.expanduser("~/.ssh/config")

    if Path(user_config_file).exists():
        with open(user_config_file, encoding="utf-8") as f:
            ssh_config = SSHConfig()
            ssh_config.parse(f)
            return ssh_config


def _get_cert_authorities(host_keys: HostKeys) -> list[CertAuthority]:
    return getattr(host_keys, "_pyinfra_cert_authorities", [])


def _validate_host_patterns(host_patterns: str) -> tuple[str, ...]:
    patterns = tuple(host_patterns.split(","))
    for pattern in patterns:
        hashed_pattern = pattern.removeprefix("!")
        if not hashed_pattern.startswith("|1|"):
            continue
        try:
            # Paramiko does not validate hashed patterns when loading known_hosts,
            # so a bad salt would only raise later during a hostname lookup.
            HostKeys.hash_host("example.com", hashed_pattern)
        except (BinasciiError, ValueError, AssertionError) as e:
            raise ValueError(f"invalid hashed host pattern {hashed_pattern!r}") from e
    return patterns


def _add_cert_authority(
    host_keys: HostKeys, host_patterns: str, key_type: str, key_data: str
) -> None:
    key = PKey.from_type_string(key_type, b64decode(key_data))
    cert_authorities = _get_cert_authorities(host_keys)
    cert_authorities.append((_validate_host_patterns(host_patterns), key))
    setattr(host_keys, "_pyinfra_cert_authorities", cert_authorities)


def _get_revoked_keys(host_keys: HostKeys) -> list[RevokedKey]:
    return getattr(host_keys, "_pyinfra_revoked_keys", [])


def _add_revoked_key(host_keys: HostKeys, host_patterns: str, key_type: str, key_data: str) -> None:
    key = PKey.from_type_string(key_type, b64decode(key_data))
    revoked_keys = _get_revoked_keys(host_keys)
    revoked_keys.append((_validate_host_patterns(host_patterns), key))
    setattr(host_keys, "_pyinfra_revoked_keys", revoked_keys)


def _hostname_matches(patterns: tuple[str, ...], *hostnames: str) -> bool:
    matched = False

    for pattern in patterns:
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:]

        if pattern.startswith("|1|"):
            matches = any(
                HostKeys.hash_host(hostname, pattern) == pattern for hostname in hostnames
            )
        else:
            # OpenSSH patterns use square brackets literally, unlike ``fnmatch``.
            escaped_pattern = pattern.replace("[", "[[]")
            matches = any(fnmatchcase(hostname, escaped_pattern) for hostname in hostnames)

        if matches:
            if negated:
                return False
            matched = True

    return matched


def _hostname_without_port(hostname: str) -> str:
    if hostname.startswith("["):
        host, separator, port = hostname[1:].rpartition("]:")
        if separator and port.isdecimal():
            return host
    return hostname


def _key_from_blob(key_blob: bytes) -> PKey:
    message = Message(key_blob)
    key_type = message.get_text()
    return PKey.from_type_string(key_type, key_blob)


def _consume_certificate_key(message: Message, key_type: str) -> bool:
    if key_type.startswith(("ssh-rsa-cert-", "rsa-sha2-256-cert-", "rsa-sha2-512-cert-")):
        message.get_mpint()
        message.get_mpint()
        return True

    if key_type == "ssh-ed25519-cert-v01@openssh.com":
        message.get_string()
        return True

    if key_type.startswith("ecdsa-sha2-") and key_type.endswith("-cert-v01@openssh.com"):
        message.get_text()
        message.get_string()
        return True

    return False


def _certificate_signature_key_bytes(key: PKey) -> bytes | None:
    public_blob = getattr(key, "public_blob", None)
    if public_blob is None or not public_blob.key_type.endswith("-cert-v01@openssh.com"):
        return None

    try:
        message = Message(public_blob.key_blob)
        cert_key_type = message.get_text()
        message.get_string()  # nonce
        if not _consume_certificate_key(message, cert_key_type):
            return None
        message.get_int64()  # serial
        message.get_int()  # certificate type
        message.get_text()  # key id
        message.get_string()  # principals
        message.get_int64()  # valid after
        message.get_int64()  # valid before
        message.get_string()  # critical options
        message.get_string()  # extensions
        message.get_string()  # reserved
        return message.get_string()  # signature key
    except SSHException:
        return None


def _key_matches_revoked(revoked_keys: list[RevokedKey], hostname: str, key: PKey) -> bool:
    if not revoked_keys:
        return False

    hostnames = (hostname, _hostname_without_port(hostname))
    key_blob = key.asbytes()
    signature_key_blob = _certificate_signature_key_bytes(key)

    for patterns, revoked_key in revoked_keys:
        if not _hostname_matches(patterns, *hostnames):
            continue
        revoked_blob = revoked_key.asbytes()
        if key_blob == revoked_blob:
            return True
        if signature_key_blob is not None and signature_key_blob == revoked_blob:
            return True

    return False


def _client_host_key_is_revoked(client, hostname: str, key: PKey) -> bool:
    for host_keys in (
        getattr(client, "_host_keys", None),
        getattr(client, "_system_host_keys", None),
    ):
        if host_keys is not None and _key_matches_revoked(
            _get_revoked_keys(host_keys), hostname, key
        ):
            return True
    return False


def _raise_if_host_key_revoked(client, hostname: str, key: PKey) -> None:
    if _client_host_key_is_revoked(client, hostname, key):
        logger.error("Host key for %s has been revoked", hostname)
        raise SSHException(f"Host key for {hostname} has been revoked")


def _raise_if_host_key_changed(client, hostname: str, key: PKey) -> None:
    """
    Reject a new key for a host whose known keys are all revoked.

    ``PyinfraHostKeys.lookup`` hides revoked keys, so Paramiko treats such a host
    as unknown and calls the missing host key policy. Without this check, revoking
    a key would let ``accept-new`` trust any other key for that host.
    """
    for host_keys in (
        getattr(client, "_host_keys", None),
        getattr(client, "_system_host_keys", None),
    ):
        if host_keys is None:
            continue
        known_keys = HostKeys.lookup(host_keys, hostname)
        if known_keys:
            raise BadHostKeyException(
                _hostname_without_port(hostname), key, next(iter(known_keys.values()))
            )


def _host_certificate_is_trusted(client, hostname: str, key: PKey) -> bool:
    host_keys = getattr(client, "_host_keys", None)
    if host_keys is None:
        return False

    cert_authorities = _get_cert_authorities(host_keys)
    if not cert_authorities:
        return False

    public_blob = getattr(key, "public_blob", None)
    if public_blob is None or not public_blob.key_type.endswith("-cert-v01@openssh.com"):
        return False

    message = Message(public_blob.key_blob)
    cert_key_type = message.get_text()
    message.get_string()  # nonce
    if not _consume_certificate_key(message, cert_key_type):
        return False

    message.get_int64()  # serial
    cert_type = message.get_int()
    if cert_type != 2:  # SSH2_CERT_TYPE_HOST
        return False

    message.get_text()  # key id
    principals = Message(message.get_string())
    valid_after = message.get_int64()
    valid_before = message.get_int64()
    message.get_string()  # critical options
    message.get_string()  # extensions
    message.get_string()  # reserved
    signature_key = message.get_string()
    signature = message.get_string()

    now = int(time())
    if now < valid_after or now > valid_before:
        return False

    certificate_hostname = _hostname_without_port(hostname)
    if not any(
        principal == certificate_hostname for principal in _iter_certificate_principals(principals)
    ):
        return False

    try:
        signing_key = _key_from_blob(signature_key)
    except (SSHException, UnknownKeyType):
        return False

    signed_data = public_blob.key_blob[: len(public_blob.key_blob) - len(signature) - 4]

    for patterns, ca_key in cert_authorities:
        if not _hostname_matches(patterns, hostname, certificate_hostname):
            continue
        if ca_key.asbytes() != signing_key.asbytes():
            continue
        if ca_key.verify_ssh_sig(signed_data, Message(signature)):
            return True

    return False


def _iter_certificate_principals(principals: Message) -> Iterator[str]:
    while principals.get_remainder():
        yield principals.get_text()


class _KnownHostKeys(dict[str, PKey]):
    # Paramiko indexes our_server_keys.keys()[0], so keys() must be a list.
    @override
    def keys(self) -> list[str]:  # type: ignore[override]
        return list(super().keys())


class _AnyHostKey(PKey):
    """
    Several known keys of one type for a single host, equal to any of them.

    Paramiko compares the server key with one known key per type, but OpenSSH
    accepts a match from any known_hosts line.
    """

    def __init__(self, keys: list[PKey]):
        self._keys = keys

    @property
    def _fields(self) -> Any:
        return self._keys[0]._fields  # type: ignore[attr-defined]

    @override
    def __eq__(self, other: object) -> bool:
        return any(key == other for key in self._keys)

    @override
    def __hash__(self) -> int:
        return hash(self._keys[0])

    @override
    def get_name(self) -> str:
        return self._keys[0].get_name()

    @override
    def asbytes(self) -> bytes:
        return self._keys[0].asbytes()


class PyinfraHostKeys(HostKeys):
    """
    HostKeys that knows every key stored for a hostname, not just one per type,
    and never returns a key marked ``@revoked`` for it.
    """

    @override
    def lookup(self, hostname: str) -> Any:
        revoked_keys = _get_revoked_keys(self)
        found: dict[str, list[PKey]] = {}
        for entry in self._entries:  # type: ignore[attr-defined]
            if entry.key is None or not self._hostname_matches(  # type: ignore[attr-defined]
                hostname, entry
            ):
                continue
            if not _key_matches_revoked(revoked_keys, hostname, entry.key):
                found.setdefault(entry.key.get_name(), []).append(entry.key)

        if not found:
            return None
        return _KnownHostKeys(
            {
                key_type: keys[0] if len(keys) == 1 else _AnyHostKey(keys)
                for key_type, keys in found.items()
            }
        )

    @override
    def check(self, hostname: str, key: PKey) -> bool:
        known_keys = self.lookup(hostname)
        return known_keys is not None and known_keys.get(key.get_name()) == key


def _load_host_keys_file(host_keys: HostKeys, filename: str) -> None:
    """
    Load a single known_hosts file, skipping any line paramiko cannot parse.

    ``HostKeys.load`` only ignores lines that raise ``SSHException``, so a line
    it fails on for any other reason (a truncated key, an unknown marker or key
    type) aborts the whole file and drops every valid key in it. That makes
    pyinfra treat known hosts as unknown and append them again (issue #1339).
    See: https://github.com/paramiko/paramiko/pull/1990
    """

    # Comments can hold any bytes, they must not make the whole file unusable.
    with open(filename, encoding="utf-8", errors="backslashreplace") as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if line.startswith("@"):
                try:
                    marker, host_patterns, key_type, key_data, *_ = line.split(None, 4)
                    if marker == "@cert-authority":
                        _add_cert_authority(host_keys, host_patterns, key_type, key_data)
                    elif marker == "@revoked":
                        _add_revoked_key(host_keys, host_patterns, key_type, key_data)
                    else:
                        raise ValueError(f"unsupported marker {marker}")
                except (BinasciiError, SSHException, UnknownKeyType, ValueError) as e:
                    logger.warning("Skipping bad host keys line %s:%i: %s", filename, lineno, e)
                continue

            try:
                entry = HostKeyEntry.from_line(line, lineno)
            # Broad by necessity: paramiko raises a bare ``Exception`` subclass
            # (``InvalidHostKey``) for undecodable key data.
            except Exception as e:
                logger.warning("Skipping bad host keys line %s:%i: %s", filename, lineno, e)
                continue

            if entry is None:
                continue

            for hostname in entry.hostnames:
                # ``HostKeys.add`` would replace a key of the same type loaded from
                # an earlier line or file, so append instead.
                host_keys._entries.append(  # type: ignore[attr-defined]
                    HostKeyEntry([hostname], entry.key)
                )


@memoize
def get_host_keys(
    filenames: tuple[str, ...], global_filenames: tuple[str, ...] = ()
) -> PyinfraHostKeys:
    """
    Load host keys from one or more files. A match in any of them is trusted.

    Args:
        filenames: User known_hosts files. A file that cannot be read is an error.
        global_filenames: System known_hosts files. A file that cannot be read is
            skipped with a warning, so it cannot block every connection.
    """
    with HOST_KEYS_LOCK:
        host_keys = PyinfraHostKeys()

        for filename in dict.fromkeys((*filenames, *global_filenames)):
            try:
                _load_host_keys_file(host_keys, filename)
            except FileNotFoundError:
                # A missing known_hosts file is normal, eg before the first
                # connection. Anything else is a failure to build the trust
                # store and must not silently continue with an empty one.
                logger.debug("Known hosts file does not exist: %s", filename)
            except OSError as e:
                if filename not in filenames:
                    logger.warning("Skipping global known hosts file %s: %s", filename, e)
                    continue
                logger.error("Failed to read known hosts file %s: %s", filename, e)
                raise SSHException(f"Failed to read known hosts file {filename}: {e}") from e
            except Exception as e:
                logger.error("Failed to parse known hosts file %s: %s", filename, e)
                raise SSHException(f"Failed to parse known hosts file {filename}: {e}") from e

        return host_keys


def _copy_host_keys(host_keys: HostKeys) -> PyinfraHostKeys:
    copied_host_keys = PyinfraHostKeys()
    # Copy Paramiko's private entries directly to preserve their order and keep
    # distinct plain and hashed records that a hostname lookup may combine.
    copied_host_keys._entries = [  # type: ignore[attr-defined]
        HostKeyEntry(list(entry.hostnames or []), entry.key)
        for entry in host_keys._entries  # type: ignore[attr-defined]
    ]

    cert_authorities = _get_cert_authorities(host_keys)
    if cert_authorities:
        setattr(copied_host_keys, "_pyinfra_cert_authorities", list(cert_authorities))

    revoked_keys = _get_revoked_keys(host_keys)
    if revoked_keys:
        setattr(copied_host_keys, "_pyinfra_revoked_keys", list(revoked_keys))

    return copied_host_keys


def _copy_new_host_keys(source_host_keys: HostKeys, target_host_keys: HostKeys) -> None:
    copied_entry_ids: set[int] = getattr(
        source_host_keys, "_pyinfra_copied_host_key_entry_ids", set()
    )
    for entry in source_host_keys._entries:  # type: ignore[attr-defined]
        if id(entry) in copied_entry_ids or entry.key is None:
            continue

        key_type = entry.key.get_name()
        hostnames_to_add = []
        for hostname in entry.hostnames or []:
            already_present = any(
                hostname in (target_entry.hostnames or [])
                and target_entry.key is not None
                and target_entry.key.get_name() == key_type
                for target_entry in target_host_keys._entries  # type: ignore[attr-defined]
            )
            if not already_present:
                hostnames_to_add.append(hostname)

        if hostnames_to_add:
            target_host_keys._entries.append(  # type: ignore[attr-defined]
                HostKeyEntry(hostnames_to_add, entry.key)
            )


class HostKeyAliasHostKeys(PyinfraHostKeys):
    _host_keys: HostKeys
    _entries: list[HostKeyEntry]
    _pyinfra_copied_host_key_entry_ids: set[int]

    def __init__(self, host_keys: HostKeys, server_hostkey_name: str, host_key_alias: str):
        copied_host_keys = _copy_host_keys(host_keys)
        self._host_keys = host_keys
        self._entries = copied_host_keys._entries  # type: ignore[attr-defined]
        self._pyinfra_copied_host_key_entry_ids = {id(entry) for entry in self._entries}
        self._server_hostkey_name = server_hostkey_name
        self._host_key_alias = host_key_alias
        cert_authorities = _get_cert_authorities(copied_host_keys)
        if cert_authorities:
            setattr(self, "_pyinfra_cert_authorities", cert_authorities)
        revoked_keys = _get_revoked_keys(copied_host_keys)
        if revoked_keys:
            setattr(self, "_pyinfra_revoked_keys", revoked_keys)

    @override
    def lookup(self, hostname):
        if hostname == self._server_hostkey_name:
            # Look up the host key by HostKeyAlias, without falling back to the connection name.
            hostname = self._host_key_alias
        return super().lookup(hostname)

    @override
    def items(self):
        hostnames = HostKeys.keys(self)
        hostname_set = set(hostnames)
        plain_hostnames = [hostname for hostname in hostnames if not hostname.startswith("|1|")]
        exact_matches: dict[str, dict[int, HostKeyEntry]] = {hostname: {} for hostname in hostnames}
        hashed_matches: dict[str, dict[int, HostKeyEntry]] = {
            hostname: {} for hostname in hostnames
        }

        # Collect exact entries in one pass. Hashed entries can also match a
        # stored plain hostname, so compare those against the plain names
        # without rescanning every entry once per hostname.
        for index, entry in enumerate(self._entries):
            entry_hostnames = entry.hostnames or []
            for entry_hostname in entry_hostnames:
                if entry_hostname in hostname_set:
                    exact_matches[entry_hostname][index] = entry

            if any(entry_hostname.startswith("|1|") for entry_hostname in entry_hostnames):
                for hostname in plain_hostnames:
                    # Reuse Paramiko's private matcher to keep its hashed-name semantics.
                    if HostKeys._hostname_matches(  # type: ignore[attr-defined]
                        self, hostname, entry
                    ):
                        hashed_matches[hostname][index] = entry

        items = {}
        for hostname in hostnames:
            hostname_keys: dict[str, PKey] = {}
            matches = exact_matches[hostname] or hashed_matches[hostname]
            for index in sorted(matches):
                entry = matches[index]
                if entry.key is not None:
                    hostname_keys.setdefault(entry.key.get_name(), entry.key)
            if hostname_keys:
                items[hostname] = hostname_keys
        return items.items()


class HostKeyAliasPolicy(MissingHostKeyPolicy):
    def __init__(self, policy, server_hostkey_name: str, host_key_alias: str):
        self._policy = policy
        self._server_hostkey_name = server_hostkey_name
        self._host_key_alias = host_key_alias

    @override
    def missing_host_key(self, client, hostname, key):
        if hostname == self._server_hostkey_name:
            hostname = self._host_key_alias
        return self._policy.missing_host_key(client, hostname, key)


class SSHClient(ParamikoClient):
    """
    An SSHClient which honors ssh_config and supports proxyjumping
    original idea at http://bitprophet.org/blog/2012/11/05/gateway-solutions/.
    """

    _system_host_keys: HostKeys
    _host_keys: HostKeys
    _host_keys_filename: str | None
    _global_host_keys_files: tuple[str, ...]

    @override
    def connect(  # type: ignore[override]
        self,
        hostname,
        _pyinfra_ssh_forward_agent=None,
        _pyinfra_ssh_config_file=None,
        _pyinfra_ssh_known_hosts_file=None,
        _pyinfra_ssh_strict_host_key_checking=None,
        _pyinfra_ssh_paramiko_connect_kwargs=None,
        **kwargs,
    ):
        _patch_paramiko_sk_key_support()
        _patch_paramiko_dss_key_value_error()

        (
            hostname,
            config,
            forward_agent,
            missing_host_key_policy,
            host_keys_files,
            keep_alive,
            identity_agent,
        ) = self.parse_config(
            hostname,
            kwargs,
            ssh_config_file=_pyinfra_ssh_config_file,
            strict_host_key_checking=_pyinfra_ssh_strict_host_key_checking,
        )
        global_host_keys_files = self._global_host_keys_files
        host_key_alias = config.pop("_pyinfra_ssh_host_key_alias", None)
        self.set_missing_host_key_policy(missing_host_key_policy)
        proxyjump_sock = config.get("sock")
        config.update(kwargs)
        if proxyjump_sock is not None:
            config["sock"] = proxyjump_sock

        if _pyinfra_ssh_known_hosts_file:
            host_keys_files = (os.path.expanduser(_pyinfra_ssh_known_hosts_file),)

        # Overwrite paramiko empty defaults with @memoize-d host keys object
        self._host_keys = get_host_keys(host_keys_files, global_host_keys_files)

        # Use the first user file for writing new host keys
        self._host_keys_filename = host_keys_files[0] if len(host_keys_files) > 0 else None

        if _pyinfra_ssh_paramiko_connect_kwargs:
            config.update(_pyinfra_ssh_paramiko_connect_kwargs)

        unwrapped_system_host_keys = self._system_host_keys
        while isinstance(unwrapped_system_host_keys, HostKeyAliasHostKeys):
            unwrapped_system_host_keys = unwrapped_system_host_keys._host_keys
        self._system_host_keys = unwrapped_system_host_keys

        unwrapped_host_keys = self._host_keys
        if host_key_alias:
            port = int(config.get("port", 22))
            server_hostkey_name = hostname if port == 22 else f"[{hostname}]:{port}"
            self._host_keys = HostKeyAliasHostKeys(
                unwrapped_host_keys, server_hostkey_name, host_key_alias
            )
            self._system_host_keys = HostKeyAliasHostKeys(
                unwrapped_system_host_keys, server_hostkey_name, host_key_alias
            )
            self.set_missing_host_key_policy(
                HostKeyAliasPolicy(missing_host_key_policy, server_hostkey_name, host_key_alias)
            )

        self._ssh_config = config
        self.identity_agent = identity_agent

        # Honor IdentityAgent from SSH config by temporarily setting SSH_AUTH_SOCK
        # so Paramiko's Agent class connects to the correct socket.
        old_auth_sock = os.environ.get("SSH_AUTH_SOCK")
        if identity_agent:
            os.environ["SSH_AUTH_SOCK"] = identity_agent
        try:
            super().connect(hostname, **config)
        except (socket.gaierror, IndexError) as original_error:
            # Paramiko 3.5.1 raises IndexError (from NoValidConnectionsError({}))
            # when getaddrinfo returns an empty list instead of raising gaierror.
            if config.get("sock") is not None:
                raise

            port = config["port"]
            try:
                addresses = socket.getaddrinfo(
                    hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM, 0, 0
                )
            except OSError:
                addresses = []

            if isinstance(original_error, IndexError) and addresses:
                # The resolver returns addresses, so this IndexError is not the
                # empty result case: do not mask it.
                raise

            candidates = []
            for family, _, _, _, address in addresses:
                # sockaddr is IPv4 (host, port), IPv6 (host, port, flow, scope), or other.
                raw_host = address[0]
                if not isinstance(raw_host, str):
                    continue
                ip = raw_host
                if family == socket.AF_INET6 and len(address) == 4:
                    scope_id: int = address[3]
                    if scope_id and "%" not in ip:
                        ip = f"{ip}%{scope_id}"
                candidates.append((ip, port))

            if not candidates:
                try:
                    candidates = [(socket.gethostbyname(hostname), port)]
                except OSError:
                    if isinstance(original_error, socket.gaierror):
                        raise original_error from None
                    raise socket.gaierror(
                        socket.EAI_NONAME,
                        f"No addresses found for {hostname}: getaddrinfo returned no results",
                    ) from None

            # Only pass timeout when it is set: timeout=None would override a
            # process-wide default from socket.setdefaulttimeout.
            create_kwargs = {}
            if config.get("timeout") is not None:
                create_kwargs["timeout"] = config["timeout"]

            # candidates is non-empty here, so last_error is set if every attempt fails.
            last_error: OSError | None = None
            for candidate in candidates:
                try:
                    sock = socket.create_connection(candidate, **create_kwargs)
                    break
                except OSError as error:
                    last_error = error
            else:
                assert last_error is not None
                raise last_error

            try:
                super().connect(hostname, **{**config, "sock": sock})
            except BaseException as connect_error:
                try:
                    sock.close()
                except Exception as close_error:
                    # close() failed, so this socket is still open. Keep it on the
                    # error that propagates: report the failure, and do not drop
                    # the only reference to what we could not release.
                    logger.warning(
                        "Failed to close fallback socket %s: %s",
                        sock,
                        close_error,
                    )
                    setattr(connect_error, "unclosed_fallback_sock", sock)
                raise
        finally:
            if host_key_alias:
                aliased_host_keys = self._host_keys
                aliased_system_host_keys = self._system_host_keys
                self._host_keys = unwrapped_host_keys
                self._system_host_keys = unwrapped_system_host_keys
                self.set_missing_host_key_policy(missing_host_key_policy)
                _copy_new_host_keys(aliased_host_keys, unwrapped_host_keys)
                _copy_new_host_keys(aliased_system_host_keys, unwrapped_system_host_keys)
            if identity_agent:
                if old_auth_sock is not None:
                    os.environ["SSH_AUTH_SOCK"] = old_auth_sock
                else:
                    os.environ.pop("SSH_AUTH_SOCK", None)

        if _pyinfra_ssh_forward_agent is not None:
            forward_agent = _pyinfra_ssh_forward_agent

        if keep_alive:
            transport = self.get_transport()
            assert transport is not None, "No transport"
            transport.set_keepalive(keep_alive)

        if forward_agent:
            transport = self.get_transport()
            assert transport is not None, "No transport"
            session = transport.open_session()
            AgentRequestHandler(session)

    def gateway(self, hostname, host_port, target, target_port, timeout=None):
        transport = self.get_transport()
        assert transport is not None, "No transport"
        return transport.open_channel(
            "direct-tcpip",
            (target, target_port),
            (hostname, host_port),
            timeout=timeout,
        )

    def parse_config(
        self,
        hostname,
        initial_cfg=None,
        ssh_config_file=None,
        strict_host_key_checking=None,
    ):
        cfg: dict = {"port": 22}
        cfg.update(initial_cfg or {})

        keep_alive = 0
        forward_agent = False
        identity_agent = None
        missing_host_key_policy = get_missing_host_key_policy(strict_host_key_checking)
        host_keys_files: tuple[str, ...] = tuple(
            os.path.expanduser(filename) for filename in DEFAULT_USER_KNOWN_HOSTS_FILES
        )
        global_host_keys_files: tuple[str, ...] = tuple(
            os.path.expanduser(filename) for filename in DEFAULT_GLOBAL_KNOWN_HOSTS_FILES
        )

        ssh_config = get_ssh_config(ssh_config_file)
        if not ssh_config:
            self._global_host_keys_files = global_host_keys_files
            return (
                hostname,
                cfg,
                forward_agent,
                missing_host_key_policy,
                host_keys_files,
                keep_alive,
                identity_agent,
            )

        host_config = ssh_config.lookup(hostname)
        if "hostkeyalias" in host_config:
            cfg["_pyinfra_ssh_host_key_alias"] = host_config["hostkeyalias"]
        forward_agent = host_config.get("forwardagent") == "yes"

        # If not overridden, apply any StrictHostKeyChecking
        if strict_host_key_checking is None and "stricthostkeychecking" in host_config:
            missing_host_key_policy = get_missing_host_key_policy(
                host_config["stricthostkeychecking"],
            )

        if "userknownhostsfile" in host_config:
            # OpenSSH supports multiple space-separated known hosts files
            host_keys_files = _expand_known_hosts_files(host_config["userknownhostsfile"])

        if "globalknownhostsfile" in host_config:
            global_host_keys_files = _expand_known_hosts_files(
                host_config["globalknownhostsfile"],
            )

        if "hostname" in host_config:
            hostname = host_config["hostname"]

        if "user" in host_config:
            cfg["username"] = host_config["user"]

        # An explicit pyinfra ``ssh_key`` (already loaded into ``pkey`` using
        # ``ssh_key_password``) wins over any ssh_config ``IdentityFile``, the
        # same way ``ssh -i`` overrides the config (issue #1852). Loading the
        # config identity here would otherwise prompt for its passphrase.
        if "identityfile" in host_config and "pkey" not in cfg:
            cfg["key_filename"] = host_config["identityfile"]
            _attach_identity_with_certificate(cfg, host_config)

        if "port" in host_config:
            cfg["port"] = int(host_config["port"])

        # Respect ``ConnectTimeout`` from ssh_config (issue #971): without this,
        # paramiko waits on its own default and a ProxyJump hop can hang for
        # minutes before failing.
        if "connecttimeout" in host_config and "timeout" not in cfg:
            cfg["timeout"] = int(host_config["connecttimeout"])

        if "serveraliveinterval" in host_config:
            keep_alive = int(host_config["serveraliveinterval"])

        if "identityagent" in host_config:
            agent_path = host_config["identityagent"]
            if agent_path.lower() != "none":
                identity_agent = os.path.expanduser(agent_path)

        proxyjump = host_config.get("proxyjump")

        if "proxycommand" in host_config:
            cfg["sock"] = _ProxyCommand(host_config["proxycommand"])

        # ``ProxyJump none`` disables jumping entirely (issue #1445), the same as
        # OpenSSH - without this we'd jump via a host literally called "none".
        elif proxyjump and proxyjump.strip().lower() != "none":
            hops = proxyjump.split(",")
            sock = None
            # Propagate the target's timeout down so hop connections and the
            # direct-tcpip channel don't hang forever when the network misbehaves
            # (issue #971). Individual hops can still override via their own
            # ``ConnectTimeout`` in ssh_config.
            target_timeout = cfg.get("timeout")

            for i, hop in enumerate(hops):
                hop_hostname, hop_config = self.derive_shorthand(ssh_config, hop)
                logger.debug("SSH ProxyJump through %s:%s", hop_hostname, hop_config["port"])

                hop_connect_kwargs = dict(hop_config)
                if "timeout" not in hop_connect_kwargs and target_timeout is not None:
                    hop_connect_kwargs["timeout"] = target_timeout

                c = SSHClient()
                c.connect(
                    hop_hostname,
                    _pyinfra_ssh_config_file=ssh_config_file,
                    sock=sock,
                    **hop_connect_kwargs,
                )

                if i == len(hops) - 1:
                    target = hostname
                    target_config = {"port": cfg["port"]}
                else:
                    target, target_config = self.derive_shorthand(ssh_config, hops[i + 1])
                    # The current hop opens this channel, so it needs the next hop's
                    # real address, not its ssh_config alias (issue #2145).
                    target = ssh_config.lookup(target).get("hostname", target)

                sock = c.gateway(
                    hostname,
                    cfg["port"],
                    target,
                    target_config["port"],
                    timeout=target_timeout,
                )
            cfg["sock"] = sock

        self._global_host_keys_files = global_host_keys_files
        return (
            hostname,
            cfg,
            forward_agent,
            missing_host_key_policy,
            host_keys_files,
            keep_alive,
            identity_agent,
        )

    @staticmethod
    def derive_shorthand(ssh_config, host_string):
        shorthand_config = {}
        user_hostport = host_string.rsplit("@", 1)
        hostport = user_hostport.pop()
        user = user_hostport[0] if user_hostport and user_hostport[0] else None
        if user:
            shorthand_config["username"] = user

        # IPv6: can't reliably tell where addr ends and port begins, so don't
        # try (and don't bother adding special syntax either, user should avoid
        # this situation by using port=).
        if hostport.count(":") > 1:
            hostname = hostport
        # IPv4: can split on ':' reliably.
        else:
            host_port = hostport.rsplit(":", 1)
            hostname = host_port.pop(0) or None
            if host_port and host_port[0]:
                shorthand_config["port"] = int(host_port[0])

        base_config = ssh_config.lookup(hostname)

        config = {
            "port": int(base_config.get("port", 22)),
            "username": base_config.get("user"),
        }
        if "connecttimeout" in base_config:
            config["timeout"] = int(base_config["connecttimeout"])
        config.update(shorthand_config)

        return hostname, config
