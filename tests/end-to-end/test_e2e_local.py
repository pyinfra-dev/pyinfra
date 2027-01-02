"""
Local integration tests - mostly checking for idempotency on file operations.
"""

import gzip
import os
import re
import shlex
import subprocess
from io import StringIO
from shutil import rmtree
from tempfile import mkdtemp

import pytest
from pyinfra.api import Config, Inventory, State
from pyinfra.api.connect import connect_all


@pytest.fixture()
def temp_dir():
    temp_dir = mkdtemp()
    try:
        yield temp_dir
    finally:
        rmtree(temp_dir)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_file_no_changes(helpers, temp_dir):
    helpers.run_check_output(  # first run = create the file
        "pyinfra -y -v @local files.file _testfile",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # second run = no changes
        "pyinfra -y -v @local files.file _testfile",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_directory_no_changes(helpers, temp_dir):
    helpers.run_check_output(  # first run = create the directory
        "pyinfra -y -v @local files.directory _testdir",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # second run = no changes
        "pyinfra -y -v @local files.directory _testdir",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # third run (remove) = remove directory
        "pyinfra -y -v @local files.directory _testdir present=False",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # fourth run (remove) = no chances
        "pyinfra -y -v @local files.directory _testdir present=False",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_link_no_changes(helpers, temp_dir):
    helpers.run_check_output(  # first run = create the link
        "pyinfra -y -v @local files.link _testlink target=_testfile",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # second run = no changes
        "pyinfra -y -v @local files.link _testlink target=_testfile",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_line_no_changes(helpers, temp_dir):
    helpers.run_check_output(  # first run = create the line
        "pyinfra -y -v @local files.line _testfile someline",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # second run = no changes
        "pyinfra -y -v @local files.line _testfile someline",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # replace the line
        "pyinfra -y -v @local files.line _testfile someline replace=anotherline",
        expected_lines=[r"@local\s+Success"],
        cwd=temp_dir,
    )

    helpers.run_check_output(  # second run replace the line = no changes
        "pyinfra -y -v @local files.line _testfile someline replace=anotherline",
        expected_lines=[r"@local\s+No changes"],
        cwd=temp_dir,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_line_ensure_newline_true(helpers, tmp_path):
    path = tmp_path / "_testfile"

    path.write_bytes(b"hello world")
    helpers.run_check_output(
        "pyinfra -y -v @local files.line _testfile someline ensure_newline=true",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert path.read_bytes() == b"hello world\nsomeline\n"

    path.write_bytes(b"hello world\n")
    helpers.run_check_output(
        "pyinfra -y -v @local files.line _testfile someline ensure_newline=true",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert path.read_bytes() == b"hello world\nsomeline\n"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_line_ensure_newline_false(helpers, tmp_path):
    path = tmp_path / "_testfile"

    path.write_bytes(b"hello world")
    helpers.run_check_output(
        "pyinfra -y -v @local files.line _testfile someline ensure_newline=false",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert path.read_bytes() == b"hello worldsomeline\n"

    path.write_bytes(b"hello world\n")
    helpers.run_check_output(
        "pyinfra -y -v @local files.line _testfile someline ensure_newline=false",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert path.read_bytes() == b"hello world\nsomeline\n"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_block_marker_with_slash(helpers, tmp_path):
    path = tmp_path / "_testfile"
    cmd = "pyinfra -y -v @local files.block _testfile content=hello 'marker=# {mark} spam/eggs'"

    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)
    assert path.read_text() == "# BEGIN spam/eggs\nhello\n# END spam/eggs\n"


# Markers that used to break the awk /regex/ literals: a slash, regex metacharacters
# (including a backslash) and both kinds of quote. Each comes with a "decoy" marker that
# looks similar (and would match as a regex) but must be left alone by files.block.
BLOCK_MARKERS = [
    pytest.param("# {mark} spam/eggs", "# {mark} spam-eggs", id="slash"),
    pytest.param("# {mark} a.b*[c]^$|(x)\\", "# {mark} aXbbbc^$|(x)\\", id="regex-metachars"),
    pytest.param('# {mark} it\'s "quoted"', '# {mark} its "quoted"', id="quotes"),
]

BLOCK_OLD_CONTENT = ["old one", "old two", "old three"]
BLOCK_NEW_CONTENT = ["new $HOME 'single' \"double\" \\backslash", "new two"]


def _write_block_deploy(tmp_path, **kwargs):
    args = ", ".join(f"{key}={value!r}" for key, value in kwargs.items())
    (tmp_path / "deploy.py").write_text(
        f"from pyinfra.operations import files\nfiles.block(path='_testfile', {args})\n",
    )


def _block_lines(marker, content):
    return [marker.format(mark="BEGIN"), *content, marker.format(mark="END")]


def _seed_block_file(path, marker, decoy):
    path.write_text(
        "\n".join(
            [
                "before",
                *_block_lines(decoy, ["decoy one"]),
                "middle",
                *_block_lines(marker, BLOCK_OLD_CONTENT),
                "after",
                *_block_lines(decoy, ["decoy two"]),
            ],
        )
        + "\n",
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("marker", "decoy"), BLOCK_MARKERS)
def test_int_local_block_update_literal_marker(helpers, tmp_path, marker, decoy):
    path = tmp_path / "_testfile"
    _seed_block_file(path, marker, decoy)
    _write_block_deploy(tmp_path, content="\n".join(BLOCK_NEW_CONTENT), marker=marker)

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    assert path.read_text().splitlines() == [
        "before",
        *_block_lines(decoy, ["decoy one"]),
        "middle",
        *_block_lines(marker, BLOCK_NEW_CONTENT),
        "after",
        *_block_lines(decoy, ["decoy two"]),
    ]

    expected = path.read_text()
    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+No changes"], cwd=tmp_path
    )
    assert path.read_text() == expected


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("marker", "decoy"), BLOCK_MARKERS)
def test_int_local_block_remove_literal_marker(helpers, tmp_path, marker, decoy):
    path = tmp_path / "_testfile"
    _seed_block_file(path, marker, decoy)
    _write_block_deploy(tmp_path, marker=marker, present=False)

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    assert path.read_text().splitlines() == [
        "before",
        *_block_lines(decoy, ["decoy one"]),
        "middle",
        "after",
        *_block_lines(decoy, ["decoy two"]),
    ]

    expected = path.read_text()
    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+No changes"], cwd=tmp_path
    )
    assert path.read_text() == expected


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.xfail(
    reason="markers are matched as substrings, so `# BEGIN spam` also matches `# BEGIN spammer`",
    strict=True,
)
@pytest.mark.parametrize("present", [True, False], ids=["update", "remove"])
def test_int_local_block_marker_prefix_of_other_marker(helpers, tmp_path, present):
    # "# BEGIN spam" is a substring of "# BEGIN spammer": that other block must be untouched
    path = tmp_path / "_testfile"
    marker = "# {mark} spam"
    other = "# {mark} spammer"
    path.write_text(
        "\n".join(
            [
                *_block_lines(other, ["other"]),
                *_block_lines(marker, BLOCK_OLD_CONTENT),
            ],
        )
        + "\n",
    )
    _write_block_deploy(tmp_path, content="new", marker=marker, present=present)

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    assert path.read_text().splitlines() == [
        *_block_lines(other, ["other"]),
        *(_block_lines(marker, ["new"]) if present else []),
    ]

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+No changes"], cwd=tmp_path
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.xfail(
    reason="without an end marker, everything after the start marker is treated as the block",
    strict=True,
)
@pytest.mark.parametrize("present", [True, False], ids=["update", "remove"])
def test_int_local_block_missing_end_marker_keeps_rest_of_file(helpers, tmp_path, present):
    path = tmp_path / "_testfile"
    path.write_text("before\n# BEGIN PYINFRA BLOCK\nold\nafter one\nafter two\n")
    _write_block_deploy(tmp_path, content="new", present=present)

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    lines = path.read_text().splitlines()
    assert "after one" in lines
    assert "after two" in lines


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.xfail(
    reason="the Block fact joins the content of duplicate blocks, so it never equals `content`",
    strict=True,
)
def test_int_local_block_update_duplicate_blocks_no_changes(helpers, tmp_path):
    path = tmp_path / "_testfile"
    marker = "# {mark} PYINFRA BLOCK"
    path.write_text(
        "\n".join(
            [
                *_block_lines(marker, ["old one"]),
                "middle",
                *_block_lines(marker, ["old two"]),
            ],
        )
        + "\n",
    )
    _write_block_deploy(tmp_path, content="new")

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    assert path.read_text().splitlines() == [
        *_block_lines(marker, ["new"]),
        "middle",
        *_block_lines(marker, ["new"]),
    ]

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py", expected_lines=[r"@local\s+No changes"], cwd=tmp_path
    )


def _git(*args, cwd):
    return subprocess.run(
        ["git", "-c", "user.name=pyinfra", "-c", "user.email=pyinfra@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_commit(message, cwd):
    _git("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", message, cwd=cwd)


@pytest.fixture()
def git_upstream(tmp_path):
    # main: one; feature: one -> two
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    _git_commit("one", cwd=upstream)
    _git("checkout", "-q", "-b", "feature", cwd=upstream)
    _git_commit("two", cwd=upstream)
    _git("checkout", "-q", "main", cwd=upstream)
    return upstream


def _shallow_clone(helpers, src, cwd):
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=cwd,
    )
    return cwd / "clone"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_shallow_branch_switch(helpers, tmp_path, git_upstream):
    src = f"file://{git_upstream}"
    clone = _shallow_clone(helpers, src, tmp_path)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=feature depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "feature"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "feature", cwd=git_upstream)
    assert _git("rev-parse", "--abbrev-ref", "feature@{upstream}", cwd=clone) == "origin/feature"
    assert _git("rev-parse", "--is-shallow-repository", cwd=clone) == "true"

    # a later run pulls new commits on the switched branch
    _git("checkout", "-q", "feature", cwd=git_upstream)
    _git_commit("three", cwd=git_upstream)
    _git_commit("four", cwd=git_upstream)
    _git("checkout", "-q", "main", cwd=git_upstream)
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=feature depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "feature", cwd=git_upstream)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_shallow_tag_switch(helpers, tmp_path, git_upstream):
    _git("tag", "--no-sign", "v1", "feature", cwd=git_upstream)
    src = f"file://{git_upstream}"
    clone = _shallow_clone(helpers, src, tmp_path)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=v1 depth=1 fetch_tags=true",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "v1", cwd=git_upstream)
    assert _git("config", "--get-all", "remote.origin.fetch", cwd=clone) == (
        "+refs/heads/main:refs/remotes/origin/main"
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_tagged_branch_no_changes(helpers, tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    _git("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "one", cwd=upstream)
    _git("tag", "--no-sign", "v1", cwd=upstream)

    cmd = f"pyinfra -y -v @local git.repo file://{upstream} clone branch=main"
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=tmp_path / "clone") == "main"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_shallow_pull(helpers, tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    _git("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "one", cwd=upstream)

    cmd = f"pyinfra -y -v @local git.repo file://{upstream} clone depth=1"
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)

    # more new commits than `depth` used to fail with "unrelated histories"
    for message in ("two", "three"):
        _git("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", message, cwd=upstream)
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)

    clone = tmp_path / "clone"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "HEAD", cwd=upstream)
    assert _git("rev-parse", "--is-shallow-repository", cwd=clone) == "true"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_switch(helpers, tmp_path, git_upstream):
    src = f"file://{git_upstream}"
    commit = _git("rev-parse", "feature", cwd=git_upstream)
    cmd = f"pyinfra -y -v @local git.repo {src} clone branch={commit}"
    clone = tmp_path / "clone"
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    assert _git("rev-parse", "HEAD", cwd=clone) == commit
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)
    assert _git("rev-parse", "HEAD", cwd=clone) == commit

    # now `commit` is not a branch tip any more
    _git("checkout", "-q", "feature", cwd=git_upstream)
    _git_commit("three", cwd=git_upstream)
    _git("checkout", "-q", "main", cwd=git_upstream)
    _git("checkout", "-q", "main", cwd=clone)
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    assert _git("rev-parse", "HEAD", cwd=clone) == commit
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_detached_commit_no_changes(helpers, tmp_path, git_upstream):
    src = f"file://{git_upstream}"
    clone = tmp_path / "clone"
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    _git("checkout", "-q", "--detach", cwd=clone)
    _git_commit("local-only", cwd=clone)
    commit = _git("rev-parse", "HEAD", cwd=clone)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch={commit}",
        expected_lines=[r"@local\s+No changes"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "HEAD", cwd=clone) == commit


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_detached_branch_switch(helpers, tmp_path, git_upstream):
    src = f"file://{git_upstream}"
    clone = _shallow_clone(helpers, src, tmp_path)
    _git("checkout", "-q", "--detach", cwd=clone)
    _git_commit("two-main", cwd=git_upstream)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=main depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "main", cwd=git_upstream)


@pytest.fixture()
def git_new_upstream(tmp_path, git_upstream):
    # a copy of `git_upstream` with a branch and a tag that only exist here
    new_upstream = tmp_path / "new-upstream"
    _git("clone", "-q", str(git_upstream), str(new_upstream), cwd=tmp_path)
    _git("checkout", "-q", "-b", "only-new", cwd=new_upstream)
    _git_commit("new", cwd=new_upstream)
    _git("tag", "--no-sign", "v-new", cwd=new_upstream)
    _git("checkout", "-q", "main", cwd=new_upstream)
    return new_upstream


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_shallow_change_src_branch_switch(
    helpers, tmp_path, git_upstream, git_new_upstream
):
    clone = _shallow_clone(helpers, f"file://{git_upstream}", tmp_path)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo file://{git_new_upstream} clone branch=only-new depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "only-new"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git(
        "rev-parse", "only-new", cwd=git_new_upstream
    )
    assert _git("rev-parse", "--abbrev-ref", "only-new@{upstream}", cwd=clone) == (
        "origin/only-new"
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_shallow_change_src_tag_switch(
    helpers, tmp_path, git_upstream, git_new_upstream
):
    clone = _shallow_clone(helpers, f"file://{git_upstream}", tmp_path)

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo file://{git_new_upstream} clone "
        "branch=v-new depth=1 fetch_tags=true",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "v-new", cwd=git_new_upstream)


def _git_file_commit(message, cwd):
    (cwd / "file").write_text(message)
    _git("add", "file", cwd=cwd)
    _git("commit", "-q", "--no-gpg-sign", "-m", message, cwd=cwd)
    return _git("rev-parse", "HEAD", cwd=cwd)


@pytest.fixture()
def git_pin_upstream(tmp_path):
    # main: one -> two -> three; feature: one -> side. `file` holds the commit message.
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git("init", "-q", "-b", "main", cwd=upstream)
    # protocol v0 only serves a commit by SHA when told to, v2 always does
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=upstream)
    for message in ("one", "two", "three"):
        _git_file_commit(message, cwd=upstream)
    _git("checkout", "-q", "-b", "feature", "main~2", cwd=upstream)
    _git_file_commit("side", cwd=upstream)
    _git("checkout", "-q", "main", cwd=upstream)
    return upstream


# (revision in `git_pin_upstream`, content of `file` at that revision)
GIT_PIN_TARGETS = [
    pytest.param("main", "three", id="default-branch-tip"),
    pytest.param("main~1", "two", id="default-branch-ancestor"),
    pytest.param("main~2", "one", id="root-commit"),
    pytest.param("feature", "side", id="other-branch-tip"),
]


def _pin_commit(helpers, cwd, src, commit, expected, extra_args=""):
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone commit={commit} {extra_args}",
        expected_lines=[rf"@local\s+{expected}"],
        cwd=cwd,
    )


def _assert_pinned(clone, commit, content):
    assert _git("rev-parse", "HEAD", cwd=clone) == commit
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "HEAD"
    assert (clone / "file").read_text() == content
    assert _git("status", "--porcelain", cwd=clone) == ""


def _write_git_repo_deploy(tmp_path, **kwargs):
    args = ", ".join(f"{key}={value!r}" for key, value in kwargs.items())
    (tmp_path / "deploy.py").write_text(
        f"from pyinfra.operations import git\ngit.repo(dest='clone', {args})\n",
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("revision", "content"), GIT_PIN_TARGETS)
def test_int_local_git_repo_commit_clone(helpers, tmp_path, git_pin_upstream, revision, content):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", revision, cwd=git_pin_upstream)
    clone = tmp_path / "clone"

    _pin_commit(helpers, tmp_path, src, commit, "Success")
    _assert_pinned(clone, commit, content)
    assert _git("rev-parse", "--is-shallow-repository", cwd=clone) == "false"

    _pin_commit(helpers, tmp_path, src, commit, "No changes")
    _assert_pinned(clone, commit, content)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("revision", "content"), GIT_PIN_TARGETS)
def test_int_local_git_repo_commit_clone_shallow(
    helpers, tmp_path, git_pin_upstream, revision, content
):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", revision, cwd=git_pin_upstream)
    clone = tmp_path / "clone"

    _pin_commit(helpers, tmp_path, src, commit, "Success", "depth=1")
    _assert_pinned(clone, commit, content)
    assert _git("rev-parse", "--is-shallow-repository", cwd=clone) == "true"
    assert _git("rev-list", "--count", "HEAD", cwd=clone) == "1"

    _pin_commit(helpers, tmp_path, src, commit, "No changes", "depth=1")
    _assert_pinned(clone, commit, content)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_clone_uppercase(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"

    _pin_commit(helpers, tmp_path, src, commit.upper(), "Success")
    _assert_pinned(clone, commit, "two")
    _pin_commit(helpers, tmp_path, src, commit.upper(), "No changes")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_clone_abbreviated(helpers, tmp_path, git_pin_upstream):
    commit = _git("rev-parse", "feature", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    # a deploy file, as the CLI reads an all-digit abbreviation as a number
    _write_git_repo_deploy(tmp_path, src=f"file://{git_pin_upstream}", commit=commit[:8])
    cmd = "pyinfra -y -v @local deploy.py"

    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    _assert_pinned(clone, commit, "side")
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)
    _assert_pinned(clone, commit, "side")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize("extra_args", ["", "depth=1"], ids=["full", "shallow"])
def test_int_local_git_repo_commit_stays_pinned(helpers, tmp_path, git_pin_upstream, extra_args):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", "main", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, commit, "Success", extra_args)

    # new upstream commits on the very branch the commit sits on are never pulled
    _git_file_commit("four", cwd=git_pin_upstream)
    _pin_commit(helpers, tmp_path, src, commit, "No changes", f"{extra_args} pull=true")
    _assert_pinned(clone, commit, "three")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_move_pin(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    two = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    side = _git("rev-parse", "feature", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, two, "Success")

    # forward, sideways and back between commits the clone already holds
    for commit, content in ((side, "side"), (two, "two"), (side, "side")):
        _pin_commit(helpers, tmp_path, src, commit, "Success")
        _assert_pinned(clone, commit, content)
        _pin_commit(helpers, tmp_path, src, commit, "No changes")

    # a commit made after the clone has to be fetched first
    four = _git_file_commit("four", cwd=git_pin_upstream)
    _pin_commit(helpers, tmp_path, src, four, "Success")
    _assert_pinned(clone, four, "four")
    _pin_commit(helpers, tmp_path, src, four, "No changes")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_shallow_move_pin(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    one = _git("rev-parse", "main~2", cwd=git_pin_upstream)
    three = _git("rev-parse", "main", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, three, "Success", "depth=1")

    # a new commit on a branch the shallow clone does not follow
    _git("checkout", "-q", "feature", cwd=git_pin_upstream)
    side_two = _git_file_commit("side-two", cwd=git_pin_upstream)
    _git("checkout", "-q", "main", cwd=git_pin_upstream)
    _pin_commit(helpers, tmp_path, src, side_two, "Success", "depth=1")
    _assert_pinned(clone, side_two, "side-two")
    _pin_commit(helpers, tmp_path, src, side_two, "No changes", "depth=1")

    # roll back to a commit behind the shallow boundary
    _pin_commit(helpers, tmp_path, src, one, "Success", "depth=1")
    _assert_pinned(clone, one, "one")
    _pin_commit(helpers, tmp_path, src, one, "No changes", "depth=1")
    assert _git("config", "--get-all", "remote.origin.fetch", cwd=clone) == (
        "+refs/heads/main:refs/remotes/origin/main"
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_detaches_branch_at_commit(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", "main", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    assert _git("rev-parse", "HEAD", cwd=clone) == commit

    _pin_commit(helpers, tmp_path, src, commit, "Success")
    _assert_pinned(clone, commit, "three")
    _pin_commit(helpers, tmp_path, src, commit, "No changes")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_back_to_branch(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    two = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, two, "Success")

    _git_file_commit("four", cwd=git_pin_upstream)
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=main",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "main", cwd=git_pin_upstream)
    assert (clone / "file").read_text() == "four"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_shallow_back_to_branch(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    three = _git("rev-parse", "main", cwd=git_pin_upstream)
    clone = _shallow_clone(helpers, src, tmp_path)

    # pin a commit ahead of the local branch, then go back to pulling that branch
    _git_file_commit("four", cwd=git_pin_upstream)
    five = _git_file_commit("five", cwd=git_pin_upstream)
    _pin_commit(helpers, tmp_path, src, five, "Success", "depth=1")
    _assert_pinned(clone, five, "five")

    _git_file_commit("six", cwd=git_pin_upstream)
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=main depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "main", cwd=git_pin_upstream)
    assert (clone / "file").read_text() == "six"
    assert _git("rev-parse", "--is-shallow-repository", cwd=clone) == "true"
    # a fast-forward: the pin fetched the history between the branch and the commit
    assert _git("rev-list", "--count", f"{three}..HEAD", cwd=clone) == "3"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_shallow_clone_back_to_branch(
    helpers, tmp_path, git_pin_upstream
):
    src = f"file://{git_pin_upstream}"
    two = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, two, "Success", "depth=1")

    _git_file_commit("four", cwd=git_pin_upstream)
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone branch=main depth=1",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    assert _git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone) == "main"
    assert _git("rev-parse", "HEAD", cwd=clone) == _git("rev-parse", "main", cwd=git_pin_upstream)
    assert (clone / "file").read_text() == "four"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_local_needs_no_remote(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    two = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )

    rmtree(git_pin_upstream)
    _pin_commit(helpers, tmp_path, src, two, "Success")
    _assert_pinned(clone, two, "two")
    _pin_commit(helpers, tmp_path, src, two, "No changes")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_local_only(helpers, tmp_path, git_pin_upstream):
    src = f"file://{git_pin_upstream}"
    clone = tmp_path / "clone"
    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone",
        expected_lines=[r"@local\s+Success"],
        cwd=tmp_path,
    )
    _git("checkout", "-q", "--detach", cwd=clone)
    commit = _git_file_commit("local-only", cwd=clone)

    _pin_commit(helpers, tmp_path, src, commit, "No changes")
    _assert_pinned(clone, commit, "local-only")

    _git("checkout", "-q", "main", cwd=clone)
    _pin_commit(helpers, tmp_path, src, commit, "Success")
    _assert_pinned(clone, commit, "local-only")


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize("extra_args", ["", "depth=1"], ids=["full", "shallow"])
def test_int_local_git_repo_commit_unknown_checks_out_nothing(
    helpers, tmp_path, git_pin_upstream, extra_args
):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone commit={'0123456789abcdef' * 2}01234567 "
        f"{extra_args}",
        expected_lines=[r"@local\s+Error"],
        cwd=tmp_path,
        expected_exit_code=1,
    )
    assert _dir_names(clone) == [".git"]

    _pin_commit(helpers, tmp_path, src, commit, "Success", extra_args)
    _assert_pinned(clone, commit, "two")
    _pin_commit(helpers, tmp_path, src, commit, "No changes", extra_args)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_git_repo_commit_unknown_keeps_existing_checkout(
    helpers, tmp_path, git_pin_upstream
):
    src = f"file://{git_pin_upstream}"
    commit = _git("rev-parse", "main~1", cwd=git_pin_upstream)
    clone = tmp_path / "clone"
    _pin_commit(helpers, tmp_path, src, commit, "Success")

    helpers.run_check_output(
        f"pyinfra -y -v @local git.repo {src} clone commit={'0123456789abcdef' * 2}01234567",
        expected_lines=[r"@local\s+Error"],
        cwd=tmp_path,
        expected_exit_code=1,
    )
    _assert_pinned(clone, commit, "two")


# (git.repo arguments next to `src`, the error they are rejected with)
GIT_COMMIT_INVALID = [
    pytest.param(
        {"branch": "main", "commit": "0123456789abcdef0123456789abcdef01234567"},
        "`branch` and `commit` cannot be used together",
        id="with-branch",
    ),
    pytest.param(
        {"commit": "main"},
        "`commit` must be a commit SHA, not: 'main'",
        id="branch-name",
    ),
    pytest.param(
        {"commit": "--orphan=pwned"},
        "`commit` must be a commit SHA, not: '--orphan=pwned'",
        id="option",
    ),
    pytest.param(
        {"commit": 1234567},
        "`commit` must be a commit SHA, not: 1234567",
        id="integer",
    ),
    pytest.param(
        {"commit": "01234567", "depth": 1},
        "`commit` must be a full commit SHA when `depth` is set, not: '01234567'",
        id="abbreviated-with-depth",
    ),
]


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("kwargs", "error"), GIT_COMMIT_INVALID)
def test_int_local_git_repo_commit_invalid(helpers, tmp_path, git_pin_upstream, kwargs, error):
    _write_git_repo_deploy(tmp_path, src=f"file://{git_pin_upstream}", **kwargs)

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py",
        expected_lines=[re.escape(error)],
        cwd=tmp_path,
        expected_exit_code=1,
    )
    assert not (tmp_path / "clone").exists()


GZ_CONTENT = b"content from the archive\n"
GZ_EXISTING_CONTENT = b"existing content\n"
GZ_COMMAND = "pyinfra -y -v @local files.unarchive src=app.conf.gz dest=dest"

GZ_BAD_OPTS = """'extra_opts=["--bogus-flag"]'"""

# (corrupt the archive, extra CLI arguments). BSD gunzip exits 0 with no output on an unknown
# option, so there the bad-extra-opts cases only fail because the operation rejects that.
GZ_FAILURES = [
    pytest.param(False, GZ_BAD_OPTS, id="bad-extra-opts"),
    pytest.param(True, "", id="corrupt-archive"),
    pytest.param(True, GZ_BAD_OPTS, id="bad-extra-opts-corrupt-archive"),
]


def _write_gz(path, corrupt=False):
    data = gzip.compress(GZ_CONTENT)
    path.write_bytes(data[: len(data) // 2] if corrupt else data)


def _dir_names(path):
    return sorted(item.name for item in path.iterdir())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("corrupt", "extra_args"), GZ_FAILURES)
def test_int_local_unarchive_gz_failed_extract_keeps_existing_file(
    helpers, tmp_path, corrupt, extra_args
):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "app.conf").write_bytes(GZ_EXISTING_CONTENT)
    _write_gz(tmp_path / "app.conf.gz", corrupt=corrupt)

    helpers.run_check_output(
        f"{GZ_COMMAND} remote_src=True {extra_args}",
        expected_lines=[r"@local\s+Error"],
        cwd=tmp_path,
        expected_exit_code=1,
    )
    assert (dest / "app.conf").read_bytes() == GZ_EXISTING_CONTENT
    assert _dir_names(dest) == ["app.conf"]


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
@pytest.mark.parametrize(("corrupt", "extra_args"), GZ_FAILURES)
def test_int_local_unarchive_gz_failed_extract_leaves_no_creates_file(
    helpers, tmp_path, corrupt, extra_args
):
    dest = tmp_path / "dest"
    dest.mkdir()
    cmd = f"{GZ_COMMAND} remote_src=True creates=dest/app.conf"

    _write_gz(tmp_path / "app.conf.gz", corrupt=corrupt)
    helpers.run_check_output(
        f"{cmd} {extra_args}",
        expected_lines=[r"@local\s+Error"],
        cwd=tmp_path,
        expected_exit_code=1,
    )
    assert _dir_names(dest) == []

    _write_gz(tmp_path / "app.conf.gz")
    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    assert (dest / "app.conf").read_bytes() == GZ_CONTENT
    assert _dir_names(dest) == ["app.conf"]

    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_unarchive_gz_upload_no_changes(helpers, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    _write_gz(tmp_path / "app.conf.gz")
    cmd = f"{GZ_COMMAND} creates=dest/app.conf"

    helpers.run_check_output(cmd, expected_lines=[r"@local\s+Success"], cwd=tmp_path)
    assert (dest / "app.conf").read_bytes() == GZ_CONTENT
    assert _dir_names(dest) == ["app.conf"]

    helpers.run_check_output(cmd, expected_lines=[r"@local\s+No changes"], cwd=tmp_path)


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_unarchive_gz_empty_file(helpers, tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    (tmp_path / "app.conf.gz").write_bytes(gzip.compress(b""))

    helpers.run_check_output(
        f"{GZ_COMMAND} remote_src=True", expected_lines=[r"@local\s+Success"], cwd=tmp_path
    )
    assert (dest / "app.conf").read_bytes() == b""
    assert _dir_names(dest) == ["app.conf"]


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_retry_resends_a_generator_stdin(helpers, tmp_path):
    dest = os.fspath(tmp_path / "out")
    marker = os.fspath(tmp_path / "marker")
    command = (
        f"cat > {shlex.quote(dest)}; "
        f"if [ -f {shlex.quote(marker)} ]; then exit 0; fi; "
        f"touch {shlex.quote(marker)}; exit 1"
    )
    (tmp_path / "deploy.py").write_text(
        "from pyinfra.operations import server\n\n"
        "server.shell(\n"
        f"    {command!r},\n"
        "    _stdin=(line for line in ['header', 'payload']),\n"
        "    _retries=1,\n"
        "    _retry_delay=0,\n"
        ")\n"
    )

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py",
        expected_lines=[r"@local\s+Success"],
        cwd=os.fspath(tmp_path),
    )

    # The first attempt consumes the generator; without buffering the retry truncates
    # the destination and writes nothing.
    assert (tmp_path / "out").read_text() == "header\npayload\n"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_sudo_retry_resends_a_generator_stdin(helpers, tmp_path):
    dest = os.fspath(tmp_path / "out")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_sudo = bin_dir / "sudo"
    fake_sudo.write_text(
        "#!/bin/sh\n"
        'if [ -z "${SUDO_ASKPASS:-}" ]; then\n'
        '    echo "sudo: a password is required" >&2\n'
        "    exit 1\n"
        "fi\n"
        "while [ $# -gt 0 ]; do\n"
        '    case "$1" in\n'
        "        -H|-A|-k|-n) shift ;;\n"
        "        -u) shift 2 ;;\n"
        "        *) break ;;\n"
        "    esac\n"
        "done\n"
        'exec "$@"\n'
    )
    fake_sudo.chmod(0o755)

    (tmp_path / "deploy.py").write_text(
        "import os\n"
        "import pyinfra.connectors.util as util\n"
        "from pyinfra.operations import server\n\n"
        'util.getpass = lambda prompt: "PASSWORD"  # pragma: allowlist secret\n'
        f"os.environ['PATH'] = {os.fspath(bin_dir)!r} + os.pathsep + os.environ['PATH']\n\n"
        "server.shell(\n"
        f"    {f'cat > {shlex.quote(dest)}'!r},\n"
        "    _stdin=(line for line in ['header', 'payload']),\n"
        "    _sudo=True,\n"
        ")\n"
    )

    helpers.run_check_output(
        "pyinfra -y -v @local deploy.py",
        expected_lines=[r"@local\s+Success"],
        cwd=os.fspath(tmp_path),
    )

    assert (tmp_path / "out").read_text() == "header\npayload\n"


@pytest.mark.end_to_end
@pytest.mark.end_to_end_local
def test_int_local_get_file_invalid_utf8_keeps_stringio_intact(tmp_path):
    source = tmp_path / "binary"
    source.write_bytes(b"\xffnot-utf8")

    inventory = Inventory(([("@local", {})], {}), override_data={})
    state = State(inventory, Config())
    connect_all(state)
    host = inventory.get_host("@local")

    destination = StringIO("stale")
    with pytest.raises(UnicodeDecodeError):
        host.get_file(os.fspath(source), destination)

    # The decode failure must not erase the destination first.
    assert destination.getvalue() == "stale"
