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
    Returns the checked out branch. On a detached ``HEAD``, falls back to
    ``git describe --all`` (e.g. the tag name).
    """

    @override
    def command(self, repo: str) -> str:
        repo = shlex.quote(repo)
        # `git describe --all` prefers tags, so a tagged branch tip would
        # report the tag instead of the branch.
        return (
            f"! test -d {repo} || (cd {repo} && (git symbolic-ref -q HEAD || git describe --all))"
        )

    @override
    def process(self, output: list[str]):
        ref = "\n".join(output)
        if ref.startswith("refs/heads/"):
            return ref.removeprefix("refs/heads/")
        return re.sub(r"(heads|tags)/", r"", ref)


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
            return f"git config {level} -l || true"

        repo = shlex.quote(repo)
        return f"! test -d {repo} || (cd {repo} && git config --local -l)"

    @override
    def process(self, output: list[str]) -> dict[str, list[str]]:
        items: dict[str, list[str]] = {}

        for line in output:
            if "=" in line:
                key, value = line.split("=", 1)
            else:
                # A valueless key is git shorthand for implicit boolean true
                key, value = line, "true"
            items.setdefault(key, []).append(value)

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
