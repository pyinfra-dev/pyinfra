from __future__ import annotations

import re
import shlex

from typing_extensions import override

from pyinfra.api.facts import FactBase


class GitFactBase(FactBase):
    @override
    def requires_command(self, *args, **kwargs) -> str:
        return "git"


class GitBranch(GitFactBase):
    """
    Returns the checked out branch, or ``None`` on a detached ``HEAD``.
    """

    @override
    def command(self, repo: str) -> str:
        repo = shlex.quote(repo)
        return f"! test -d {repo} || (cd {repo} && git symbolic-ref -q HEAD || true)"

    @override
    def process(self, output: list[str]) -> str | None:
        if not output:
            return None
        return "\n".join(output).removeprefix("refs/heads/")


class GitTag(GitFactBase):
    @override
    def command(self, repo: str) -> str:
        repo = shlex.quote(repo)
        return f"! test -d {repo} || (cd {repo} && git tag)"

    @override
    def process(self, output):
        return output


class GitConfig(GitFactBase):
    default = dict

    @override
    def command(self, repo=None, system=False) -> str:
        if repo is None:
            level = "--system" if system else "--global"
            return f"git --no-pager config {level} -l -z || true"

        repo = shlex.quote(repo)
        return f"! test -d {repo} || (cd {repo} && git --no-pager config --local -l -z)"

    @override
    def process(self, output: list[str]) -> dict[str, list[str]]:
        items: dict[str, list[str]] = {}

        # Values can contain newlines, so entries are NUL separated: "key\nvalue\0"
        for entry in "\n".join(output).split("\0"):
            key, separator, value = entry.partition("\n")
            # A pseudoTTY (_get_pty) turns "\n" into "\r\n"
            key = key.removesuffix("\r")
            if not key:
                continue
            # A valueless key is git shorthand for implicit boolean true
            items.setdefault(key, []).append(value if separator else "true")

        return items


class GitTrackingBranch(GitFactBase):
    @override
    def command(self, repo: str) -> str:
        repo = shlex.quote(repo)
        return rf"! test -d {repo} || (cd {repo} && git status --branch --porcelain)"

    @override
    def process(self, output):
        if not output:
            return None

        m = re.search(r"\.{3}(\S+)\b", list(output)[0])
        if m:
            return m.group(1)
        return None


_SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


class GitLocalCommit(GitFactBase):
    """
    Returns the SHA of ``ref`` (defaults to ``HEAD``) in a local git repository,
    or ``None`` when the repository does not exist, the ref is unknown, or the
    command fails.
    """

    @override
    def command(self, repo: str, ref: str = "HEAD") -> str:
        repo = shlex.quote(repo)
        ref = shlex.quote(ref)
        return f"! test -d {repo} || (cd {repo} && git rev-parse {ref} 2>/dev/null) || true"

    @override
    def process(self, output: list[str]):
        if not output:
            return None
        line = output[0].strip()
        return line if _SHA_RE.fullmatch(line) else None


class GitRemoteBranchCommit(GitFactBase):
    """
    Returns the SHA of the tip of ``branch`` on ``remote`` as reported by
    ``git ls-remote``. Returns ``None`` when the remote is unreachable, the
    branch does not exist on the remote, or the repository is missing.
    """

    @override
    def command(self, repo: str, remote: str = "origin", branch: str | None = None) -> str:
        repo = shlex.quote(repo)
        remote = shlex.quote(remote)
        ref = shlex.quote(branch if branch else "HEAD")
        return f"! test -d {repo} || (cd {repo} && git ls-remote {remote} {ref} 2>/dev/null | head -n1)"

    @override
    def process(self, output: list[str]):
        if not output:
            return None
        parts = output[0].strip().split("\t", 1)
        if parts and _SHA_RE.fullmatch(parts[0]):
            return parts[0]
        return None
