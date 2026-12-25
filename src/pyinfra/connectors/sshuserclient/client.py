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

from gevent.lock import BoundedSemaphore
from gevent.socket import wait_write
from paramiko import (
    HostKeys,
    MissingHostKeyPolicy,
    ProxyCommand,
    ProxyCommandFailure,
    SSHClient as ParamikoClient,
    SSHException,
)
from paramiko.agent import Agent, AgentKey, AgentRequestHandler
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
IDENTITY_AGENT_LOCK = BoundedSemaphore()

CertAuthority = tuple[tuple[str, ...], PKey]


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
        if _host_certificate_is_trusted(client, hostname, key):
            return

        logger.error("No host key for %s found in known_hosts", hostname)
        raise SSHException(f"StrictPolicy: No host key for {hostname} found in known_hosts")


def append_hostkey(client, hostname, key):
    """Append hostname to the clients host_keys_file"""

    if client._host_keys_filename is None:
        logger.warning("No host keys filename, not saving key for: %s", hostname)
        return

    with HOST_KEYS_LOCK:
        # The paramiko client saves host keys incorrectly whereas the host keys object does
        # this correctly, so use that with the client filename variable.
        # See: https://github.com/paramiko/paramiko/pull/1989
        host_key_entry = HostKeyEntry([hostname], key)
        if host_key_entry is None:
            raise SSHException(
                f"Append Hostkey: Failed to parse host {hostname}, could not append to hostfile",
            )
        with open(client._host_keys_filename, "a") as host_keys_file:
            hk_entry = host_key_entry.to_line()
            if hk_entry is None:
                raise SSHException(f"Append Hostkey: Failed to append hostkey ({host_key_entry})")

            host_keys_file.write(hk_entry)


class AcceptNewPolicy(MissingHostKeyPolicy):
    @override
    def missing_host_key(self, client, hostname, key):
        if _host_certificate_is_trusted(client, hostname, key):
            return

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
        if _host_certificate_is_trusted(client, hostname, key):
            return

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
        logger.warning("No host key for %s found in known_hosts", hostname)


def _read_pubkey_file_blob(path: Path) -> bytes | None:
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            continue
        try:
            return b64decode(parts[1], validate=True)
        except (BinasciiError, ValueError):
            return None
    return None


def _read_openssh_private_key_pub_blob(path: Path) -> bytes | None:
    """
    Extract the unencrypted public key blob from an OpenSSH private key header
    (``openssh-key-v1``) without decrypting the private key or prompting for a
    passphrase.
    """
    try:
        content = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    lines = [line.strip() for line in content.splitlines() if line.strip()]
    if not lines or lines[0] != "-----BEGIN OPENSSH PRIVATE KEY-----":
        return None
    end_idx = None
    for idx, line in enumerate(lines[1:], 1):
        if line == "-----END OPENSSH PRIVATE KEY-----":
            end_idx = idx
            break
    if end_idx is None:
        return None
    try:
        raw = b64decode("".join(lines[1:end_idx]))
    except (BinasciiError, ValueError):
        return None
    magic = b"openssh-key-v1\x00"
    if not raw.startswith(magic):
        return None
    try:
        msg = Message(raw[len(magic) :])
        msg.get_string()  # ciphername
        msg.get_string()  # kdfname
        msg.get_string()  # kdfoptions
        if msg.get_int() < 1:
            return None
        pub_blob = msg.get_string()
        return pub_blob or None
    except Exception:
        return None


def _read_identity_public_blob(expanded: Path) -> bytes | None:
    if expanded.suffix == ".pub":
        return _read_pubkey_file_blob(expanded) if expanded.is_file() else None

    pub_sidecar = Path(f"{expanded}.pub")
    if pub_sidecar.is_file():
        blob = _read_pubkey_file_blob(pub_sidecar)
        if blob is not None:
            return blob

    if expanded.is_file():
        return _read_openssh_private_key_pub_blob(expanded)

    return None


def _open_identity_agent(
    identity_agent: str | None,
) -> tuple[Agent | None, tuple[AgentKey, ...]]:
    with IDENTITY_AGENT_LOCK:
        old_auth_sock = os.environ.get("SSH_AUTH_SOCK")
        if identity_agent:
            os.environ["SSH_AUTH_SOCK"] = identity_agent
        agent: Agent | None = None
        try:
            agent = Agent()
            keys = agent.get_keys()
        except (OSError, SSHException) as e:
            if agent is not None:
                agent.close()
            logger.debug("Could not query SSH agent for identity lookup: %s", e)
            return None, ()
        finally:
            if identity_agent:
                if old_auth_sock is not None:
                    os.environ["SSH_AUTH_SOCK"] = old_auth_sock
                else:
                    os.environ.pop("SSH_AUTH_SOCK", None)

    if not keys:
        agent.close()
        return None, ()
    return agent, keys


def _find_matching_agent_key(
    pub_blob: bytes,
    agent_keys: tuple[AgentKey, ...],
) -> AgentKey | None:
    for agent_key in agent_keys:
        if getattr(agent_key, "blob", None) == pub_blob:
            return agent_key
    for agent_key in agent_keys:
        if agent_key.asbytes() == pub_blob:
            return agent_key
    return None


def _attach_certificate_to_agent_key(
    agent_key: AgentKey,
    expanded: Path,
    certificate_filename: str | None,
) -> None:
    if certificate_filename is not None:
        expanded_cert = Path(certificate_filename).expanduser()
        if expanded_cert.is_file():
            agent_key.load_certificate(str(expanded_cert))
        return

    if agent_key.get_name().endswith("-cert-v01@openssh.com"):
        return

    base = Path(str(expanded)[:-4]) if expanded.suffix == ".pub" else expanded
    implicit_cert = Path(f"{base}-cert.pub")
    if implicit_cert.is_file():
        agent_key.load_certificate(str(implicit_cert))


def _attach_identity_with_certificate(
    cfg: dict,
    host_config: dict,
    *,
    allow_agent: bool = True,
    identity_agent: str | None = None,
) -> Agent | None:
    """
    Replace ``cfg["key_filename"]`` with a pre-built ``pkey`` when an ssh_config
    ``IdentityFile`` exists on disk. When ``allow_agent`` is enabled and the
    matching key is already loaded in the SSH agent, prefer the agent's
    :class:`~paramiko.agent.AgentKey` without reading or decrypting the private
    key file (issue #2066). Honours ``CertificateFile`` directives and falls
    back to the implicit ``<key>-cert.pub`` lookup so OpenSSH-style CA auth
    works without explicit pyinfra ``ssh_key`` configuration (issue #1569).
    Silent fall-through when no identity exists keeps the legacy paramiko
    ``key_filename`` flow for missing or otherwise unloadable files. An encrypted
    identity not present in the agent prompts for its passphrase under the CLI
    and raises in API mode, both handled inside :func:`load_key_with_certificate`
    (issue #1917).
    """

    identity_files = host_config.get("identityfile") or []
    if isinstance(identity_files, str):
        identity_files = [identity_files]

    certificate_files = host_config.get("certificatefile") or []
    if isinstance(certificate_files, str):
        certificate_files = [certificate_files]
    certificate_filename = certificate_files[0] if certificate_files else None

    agent: Agent | None = None
    agent_keys: tuple[AgentKey, ...] = ()
    agent_queried = False

    try:
        for identity_file in identity_files:
            expanded = Path(identity_file).expanduser()

            if allow_agent:
                pub_blob = _read_identity_public_blob(expanded)
                if pub_blob is not None:
                    if not agent_queried:
                        agent, agent_keys = _open_identity_agent(identity_agent)
                        agent_queried = True
                    matched = _find_matching_agent_key(pub_blob, agent_keys)
                    if matched is not None:
                        try:
                            _attach_certificate_to_agent_key(
                                matched,
                                expanded,
                                certificate_filename,
                            )
                        except (ValueError, SSHException, OSError) as e:
                            logger.debug(
                                "Could not attach certificate to agent identity %s: %s",
                                identity_file,
                                e,
                            )
                        cfg["pkey"] = matched
                        cfg.pop("key_filename", None)
                        matched_agent = agent
                        agent = None
                        return matched_agent

            if not expanded.is_file():
                continue
            try:
                cfg["pkey"] = load_key_with_certificate(
                    key_filename=identity_file,
                    certificate_filename=certificate_filename,
                )
            except (PyinfraError, ValueError, SSHException, OSError) as e:
                logger.debug("Could not load identity %s with certificate: %s", identity_file, e)
                continue
            cfg.pop("key_filename", None)
            return None
        return None
    finally:
        if agent is not None:
            agent.close()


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


def _add_cert_authority(
    host_keys: HostKeys, host_patterns: str, key_type: str, key_data: str
) -> None:
    key = PKey.from_type_string(key_type, b64decode(key_data))
    cert_authorities = _get_cert_authorities(host_keys)
    cert_authorities.append((tuple(host_patterns.split(",")), key))
    setattr(host_keys, "_pyinfra_cert_authorities", cert_authorities)


def _hostname_matches(patterns: tuple[str, ...], *hostnames: str) -> bool:
    matched = False

    for pattern in patterns:
        negated = pattern.startswith("!")
        if negated:
            pattern = pattern[1:]

        # OpenSSH patterns use square brackets literally, unlike ``fnmatch``.
        pattern = pattern.replace("[", "[[]")
        if any(fnmatchcase(hostname, pattern) for hostname in hostnames):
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


def _load_host_keys_file(host_keys: HostKeys, filename: str) -> None:
    """
    Load a single known_hosts file, skipping any line paramiko cannot parse.

    ``HostKeys.load`` only ignores lines that raise ``SSHException``, so a line
    it fails on for any other reason (``@cert-authority``/``@revoked`` markers,
    a truncated key) aborts the whole file and drops every valid key in it. That
    makes pyinfra treat known hosts as unknown and append them again (issue
    #1339). See: https://github.com/paramiko/paramiko/pull/1990
    """

    with open(filename) as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            if line.startswith("@cert-authority "):
                try:
                    _, host_patterns, key_type, key_data, *_ = line.split(None, 4)
                    _add_cert_authority(host_keys, host_patterns, key_type, key_data)
                except (BinasciiError, SSHException, UnknownKeyType, ValueError) as e:
                    logger.warning("Skipping bad host CA line %s:%i: %s", filename, lineno, e)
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
                host_keys.add(hostname, entry.key.get_name(), entry.key)


@memoize
def get_host_keys(filenames):
    """
    Load host keys from one or more files.

    Args:
        filenames: A tuple of filenames to load host keys from.
    """
    with HOST_KEYS_LOCK:
        host_keys = HostKeys()

        for filename in filenames:
            try:
                _load_host_keys_file(host_keys, filename)
            # A missing or unreadable known_hosts file is not fatal, the keys
            # from any other files should still be used.
            except Exception as e:
                logger.warning("Failed to load host keys from %s: %s", filename, e)

        return host_keys


def _copy_host_keys(host_keys: HostKeys) -> HostKeys:
    copied_host_keys = HostKeys()
    # Copy Paramiko's private entries directly to preserve their order and keep
    # distinct plain and hashed records that a hostname lookup may combine.
    copied_host_keys._entries = [  # type: ignore[attr-defined]
        HostKeyEntry(list(entry.hostnames or []), entry.key)
        for entry in host_keys._entries  # type: ignore[attr-defined]
    ]

    cert_authorities = _get_cert_authorities(host_keys)
    if cert_authorities:
        setattr(copied_host_keys, "_pyinfra_cert_authorities", list(cert_authorities))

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


class HostKeyAliasHostKeys(HostKeys):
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
    _identity_agent_conn: Agent | None = None

    def _close_identity_agent(self) -> None:
        if self._identity_agent_conn is not None:
            self._identity_agent_conn.close()
            self._identity_agent_conn = None

    @override
    def close(self) -> None:
        try:
            super().close()
        finally:
            self._close_identity_agent()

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
        host_key_alias = config.pop("_pyinfra_ssh_host_key_alias", None)
        self.set_missing_host_key_policy(missing_host_key_policy)
        proxyjump_sock = config.get("sock")
        config.update(kwargs)
        if proxyjump_sock is not None:
            config["sock"] = proxyjump_sock

        if _pyinfra_ssh_known_hosts_file:
            host_keys_files = (os.path.expanduser(_pyinfra_ssh_known_hosts_file),)

        # Overwrite paramiko empty defaults with @memoize-d host keys object
        self._host_keys = get_host_keys(host_keys_files)

        # Use the first file for writing new host keys
        if len(host_keys_files) > 0:
            self._host_keys_filename = host_keys_files[0]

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
            self._close_identity_agent()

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
        host_keys_files: tuple[str, ...] = (os.path.expanduser("~/.ssh/known_hosts"),)

        ssh_config = get_ssh_config(ssh_config_file)
        if not ssh_config:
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
            host_keys_files = tuple(
                os.path.expanduser(f) for f in host_config["userknownhostsfile"].split()
            )

        if "hostname" in host_config:
            hostname = host_config["hostname"]

        if "user" in host_config:
            cfg["username"] = host_config["user"]

        identity_agent_disabled = False
        if "identityagent" in host_config:
            agent_path = host_config["identityagent"]
            if agent_path.lower() == "none":
                identity_agent_disabled = True
            else:
                identity_agent = os.path.expanduser(agent_path)

        if "port" in host_config:
            cfg["port"] = int(host_config["port"])

        # Respect ``ConnectTimeout`` from ssh_config (issue #971): without this,
        # paramiko waits on its own default and a ProxyJump hop can hang for
        # minutes before failing.
        if "connecttimeout" in host_config and "timeout" not in cfg:
            cfg["timeout"] = int(host_config["connecttimeout"])

        if "serveraliveinterval" in host_config:
            keep_alive = int(host_config["serveraliveinterval"])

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

        # An explicit pyinfra ``ssh_key`` (already loaded into ``pkey`` using
        # ``ssh_key_password``) wins over any ssh_config ``IdentityFile``, the
        # same way ``ssh -i`` overrides the config (issue #1852). Loading the
        # config identity here would otherwise prompt for its passphrase.
        # Resolved after ProxyCommand/ProxyJump so a failed jump hop does not
        # leak an open agent connection or prompt for the target key.
        if "identityfile" in host_config and "pkey" not in cfg:
            cfg["key_filename"] = host_config["identityfile"]
            self._close_identity_agent()
            use_agent = bool(cfg.get("allow_agent", True)) and not identity_agent_disabled
            self._identity_agent_conn = _attach_identity_with_certificate(
                cfg,
                host_config,
                allow_agent=use_agent,
                identity_agent=identity_agent,
            )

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
