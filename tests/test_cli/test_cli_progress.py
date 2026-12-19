"""Unit tests for the live progress tree routing and the TTY output-loss fixes.

The live tree is only active on a TTY, which pytest cannot easily provide, so
these exercise the routing logic directly rather than through a subprocess.
"""

from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pyinfra_cli.log import _is_lifecycle_noise
from pyinfra.api.renderable import Diff
from pyinfra.api.operation import OperationMeta
from pyinfra.connectors.util import CommandOutput, OutputLine

from pyinfra_cli.progress import DeployProgress, DetailItem, NodeKind, NodeStatus, is_tree_active


def _make_progress(verbose: bool = False) -> DeployProgress:
    # DeployProgress only needs `state` for the op-node helpers, which we drive
    # with a mock below, so a bare mock state is enough here.
    return DeployProgress(MagicMock(), verbose=verbose)


class TestLifecycleNoiseGate:
    """Fix B/C: only lifecycle noise is verbose-gated; deploy output is not."""

    def test_lifecycle_messages_are_noise(self):
        assert _is_lifecycle_noise("Connected")
        assert _is_lifecycle_noise("Ready: apt.packages")
        assert _is_lifecycle_noise("Disconnected")
        assert _is_lifecycle_noise("noop: user already exists")

    def test_deploy_output_is_not_noise(self):
        # Real deploy output / diffs must always route to the host node.
        assert not _is_lifecycle_noise("Will modify /etc/hosts")
        assert not _is_lifecycle_noise("- old line")
        assert not _is_lifecycle_noise("+ new line")
        assert not _is_lifecycle_noise("some command output")


class TestSerialNoWaitLazyNodes:
    """Fix A: --serial/--no-wait never fire operation_start, so the op node must
    be created lazily on first host activity or all host output is dropped."""

    def _mock_state_for_op(self, op_hash: str, host):
        state = MagicMock()
        op_meta = MagicMock()
        op_meta.names = ["server.shell (echo hi)"]
        state.get_op_meta.return_value = op_meta
        state.inventory.get_active_hosts.return_value = [host]
        state.ops = {host: {op_hash: object()}}
        state.get_op_data_for_host.return_value.global_arguments = {"_ignore_errors": False}
        return state

    def test_operation_host_start_creates_op_node_without_operation_start(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        op_hash = "abc123"
        state = self._mock_state_for_op(op_hash, host)

        # operation_start is intentionally NOT called (mirrors --serial/--no-wait)
        progress.operation_host_start(state, host, op_hash)

        # The op node was lazily created, and the host node registered so
        # add_host_detail has somewhere to attach output.
        assert op_hash in progress._op_nodes
        assert progress._active_host_node.get(host.name) is not None

        # Host-attributed output is now retained rather than dropped.
        progress.add_host_detail(host.name, "hello from serial")
        node = progress._active_host_node[host.name]
        assert DetailItem(text="hello from serial") in node.detail_lines

    def test_finalize_pending_ops_marks_running_op_success(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        op_hash = "abc123"
        state = self._mock_state_for_op(op_hash, host)

        progress.operation_host_start(state, host, op_hash)
        progress.operation_host_success(state, host, op_hash)
        # operation_end never fires under --serial/--no-wait; the op node lingers
        # as RUNNING until finalised.
        assert progress._op_nodes[op_hash].status == NodeStatus.RUNNING

        progress._finalize_pending_ops()
        assert progress._op_nodes[op_hash].status == NodeStatus.OK

    def test_finalize_pending_ops_marks_failed_op_error(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        op_hash = "abc123"
        state = self._mock_state_for_op(op_hash, host)

        progress.operation_host_start(state, host, op_hash)
        progress.operation_host_error(state, host, op_hash)

        progress._finalize_pending_ops()
        assert progress._op_nodes[op_hash].status == NodeStatus.ERROR


class TestAddHostDetailDropsWhenNoNode:
    """add_host_detail is a safe no-op when a host has no active node (e.g. a
    line arrives before any phase started); it must never raise."""

    def test_no_node_is_noop(self):
        progress = _make_progress()
        # Should not raise even though no node exists for this host.
        progress.add_host_detail("@fake/unknown", "orphan line")
        assert progress._active_host_node.get("@fake/unknown") is None


class TestNodeKindEnum:
    def test_kinds_exist(self):
        assert NodeKind.OPERATION
        assert NodeKind.HOST


class TestInlineHostStatus:
    """The per-host terminal status shows inline on the host node (green
    Success / cyan No changes), not as a dimmed detail line below."""

    def _host_node(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        op_hash = "abc123"
        op_meta = MagicMock()
        op_meta.names = ["server.shell"]
        state = MagicMock()
        state.get_op_meta.return_value = op_meta
        state.inventory.get_active_hosts.return_value = [host]
        state.ops = {host: {op_hash: object()}}
        progress.operation_host_start(state, host, op_hash)
        return progress, progress._active_host_node[host.name]

    def test_success_is_inline_and_green(self):
        progress, node = self._host_node()
        progress.add_host_status("@fake/web-1", "Success", changed=True)
        assert node.status == NodeStatus.OK
        assert node.detail == "Success"
        assert node.detail_style == "green"
        # Not duplicated as a dimmed detail line.
        assert node.detail_lines == []

    def test_no_changes_is_inline_and_cyan(self):
        progress, node = self._host_node()
        progress.add_host_status("@fake/web-1", "No changes", changed=False)
        assert node.detail == "No changes"
        assert node.detail_style == "cyan"
        assert node.detail_lines == []

    def test_other_output_still_a_detail_line(self):
        progress, node = self._host_node()
        progress.add_host_detail("@fake/web-1", "some command output")
        assert node.detail_lines == [DetailItem(text="some command output")]

    def test_operation_host_success_keeps_inline_detail(self):
        progress, node = self._host_node()
        # Status line arrives first, then the success callback fires.
        progress.add_host_status("@fake/web-1", "Success", changed=True)
        state = MagicMock()
        host = MagicMock()
        host.name = "@fake/web-1"
        progress.operation_host_success(state, host, "abc123")
        # The callback must not clobber the inline detail.
        assert node.detail == "Success"
        assert node.detail_style == "green"

    @pytest.mark.parametrize("text", ["Success", "Success: deployed", "No changes required"])
    def test_command_output_matching_status_is_retained(self, text):
        progress, node = self._host_node()
        progress.add_host_detail("@fake/web-1", text)
        progress.add_host_status("@fake/web-1", "Success", changed=True)
        assert node.detail_lines == [DetailItem(text=text)]
        assert node.detail == "Success"


class TestHostRenderable:
    """Rich descriptor blocks (diffs, code blocks) are stored as renderable
    detail items and rendered via the registry; they are exempt from the
    running tail-truncation."""

    def _host_node(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        op_hash = "abc123"
        op_meta = MagicMock()
        op_meta.names = ["files.put"]
        state = MagicMock()
        state.get_op_meta.return_value = op_meta
        state.inventory.get_active_hosts.return_value = [host]
        state.ops = {host: {op_hash: object()}}
        progress.operation_host_start(state, host, op_hash)
        return progress, progress._active_host_node[host.name]

    def test_add_host_renderable_appends_item(self):
        progress, node = self._host_node()
        diff = Diff("@@ -1,1 +1,1 @@\n- old\n+ new")
        progress.add_host_renderable("@fake/web-1", diff)
        assert node.detail_lines == [DetailItem(descriptor=diff)]

    def test_add_host_renderable_no_node_is_noop(self):
        progress = _make_progress()
        # No active node for this host -> must not raise.
        progress.add_host_renderable("@fake/unknown", Diff("@@ -1 +1 @@\n- a\n+ b"))

    def test_renderable_item_survives_running_truncation(self):
        progress, node = self._host_node()
        # Many plain lines + one renderable; while RUNNING plain lines are
        # tail-trimmed but the renderable is always kept.
        for i in range(10):
            node.add_detail_line(f"line {i}")
        node.add_detail_renderable(Diff("@@ -1 +1 @@\n- a\n+ b"))
        assert node.status == NodeStatus.RUNNING

        table = MagicMock()
        rendered = []
        table.add_row.side_effect = lambda *cols: rendered.append(cols)
        node.render_rows(table)

        # The renderable block is rendered (Padding-wrapped) even though most
        # plain lines were tail-truncated.
        from rich.padding import Padding

        assert any(isinstance(cols[1], Padding) for cols in rendered)
        # Plain lines were tail-truncated (at most RUNNING_DETAIL_LINES kept).
        plain_kept = sum(1 for cols in rendered if "line " in str(cols))
        assert plain_kept <= 5


@pytest.mark.parametrize(
    ("terminal", "json_output", "setting", "expected"),
    [
        (True, False, "off", False),
        (True, False, "on", True),
        (True, True, "on", False),
        (False, False, "on", False),
    ],
)
def test_tree_respects_output_mode_and_progress_opt_out(
    monkeypatch, terminal, json_output, setting, expected
):
    monkeypatch.setenv("PYINFRA_PROGRESS", setting)
    with (
        patch("pyinfra_cli.progress.console") as console,
        patch("pyinfra_cli.progress._stderr_is_tty", return_value=terminal),
    ):
        console.is_terminal = terminal
        assert is_tree_active(json_output) is expected


def test_tree_requires_real_tty_even_when_color_is_forced(monkeypatch):
    # FORCE_COLOR makes Rich report a terminal although stderr is redirected.
    monkeypatch.delenv("PYINFRA_PROGRESS", raising=False)
    with (
        patch("pyinfra_cli.progress.console") as console,
        patch("pyinfra_cli.progress._stderr_is_tty", return_value=False),
    ):
        console.is_terminal = True
        assert is_tree_active(False) is False


class TestStaleRoutes:
    def _progress_with_connect_node(self):
        progress = _make_progress()
        host = MagicMock()
        host.name = "@fake/web-1"
        root = progress.add_step("Connecting", total=1)
        progress._active_host_node[host.name] = root.add(host.name)
        return progress, host

    def test_unrouted_output_is_reported_for_console_fallback(self):
        progress = _make_progress()
        assert progress.add_host_detail("@fake/unknown", "x") is False
        assert progress.add_host_renderable("@fake/unknown", Diff("d")) is False

    def test_new_region_clears_host_routes(self):
        progress, host = self._progress_with_connect_node()
        assert progress.add_host_detail(host.name, "kept") is True
        progress._reset_routes()
        assert progress.add_host_detail(host.name, "stderr line") is False

    def test_rotating_region_clears_host_routes(self):
        progress, host = self._progress_with_connect_node()
        progress._live = MagicMock(is_started=False)
        with patch.object(progress, "_new_live", return_value=MagicMock()):
            progress._rotate_region()
        assert progress.add_host_detail(host.name, "stderr line") is False


class TestOperationLifecycle:
    def _setup(self):
        host = MagicMock()
        host.name = "@fake/web-1"
        state = MagicMock()
        state.get_op_meta.return_value.names = ["deploy.py | operation"]
        state.inventory.get_active_hosts.return_value = [host]
        state.ops = {host: {"parent": object(), "child": object()}}
        state.get_op_data_for_host.return_value.global_arguments = {"_ignore_errors": False}
        return DeployProgress(state), state, host

    @pytest.mark.parametrize("outcome", ["success", "error", "skipped"])
    def test_nested_operation_restores_parent_output_route(self, outcome):
        progress, state, host = self._setup()
        progress.operation_host_start(state, host, "parent")
        parent = progress._active_host_node[host.name]
        progress.operation_host_start(state, host, "child")
        child = progress._active_host_node[host.name]
        progress.add_host_detail(host.name, "child output")

        getattr(progress, f"operation_host_{outcome}")(state, host, "child")
        progress.add_host_detail(host.name, "parent output")
        progress.add_host_renderable(host.name, Diff("parent diff"))
        progress.add_host_status(host.name, "Success", changed=True)
        progress.operation_host_success(state, host, "parent")

        assert child.detail_lines == [DetailItem(text="child output")]
        assert parent.detail_lines == [
            DetailItem(text="parent output"),
            DetailItem(descriptor=Diff("parent diff")),
        ]
        assert parent.detail == "Success"
        assert not progress._host_op_stack

    def test_ignored_error_does_not_fail_operation_or_file(self):
        progress, state, host = self._setup()
        state.get_op_data_for_host.return_value.global_arguments["_ignore_errors"] = True
        progress.operation_host_start(state, host, "parent")
        node = progress._active_host_node[host.name]
        progress.add_host_detail(host.name, "command failed", is_error=True)
        progress.operation_host_error(state, host, "parent")
        progress.operation_end(state, "parent")

        assert node.status == NodeStatus.OK
        assert node.detail == "error ignored"
        assert node.detail_style == "yellow"
        assert node.detail_lines == [DetailItem(text="command failed", is_error=True)]
        assert progress._op_nodes["parent"].status == NodeStatus.OK
        assert progress._file_nodes["deploy.py"].status == NodeStatus.OK
        assert not progress._error_hosts

    def test_file_group_runs_again_when_another_operation_starts(self):
        progress, state, host = self._setup()
        progress.operation_host_start(state, host, "parent")
        progress.operation_host_success(state, host, "parent")
        progress.operation_end(state, "parent")
        group = progress._file_nodes["deploy.py"]
        assert group.status == NodeStatus.OK

        progress.operation_host_start(state, host, "child")
        assert group.status == NodeStatus.RUNNING
        progress.operation_host_success(state, host, "child")
        progress._finalize_pending_ops()
        assert group.status == NodeStatus.OK

    @pytest.mark.parametrize("failed", [False, True])
    @pytest.mark.parametrize("finalize", ["operation_end", "region_exit"])
    def test_file_groups_finish_with_their_children(self, failed, finalize):
        progress, state, host = self._setup()
        progress.operation_host_start(state, host, "parent")
        progress.operation_host_start(state, host, "child")
        progress.operation_host_success(state, host, "child")
        progress.operation_end(state, "child")
        group = progress._file_nodes["deploy.py"]
        assert group.status == NodeStatus.RUNNING

        if failed:
            progress.operation_host_error(state, host, "parent")
        else:
            progress.operation_host_success(state, host, "parent")
        if finalize == "operation_end":
            progress.operation_end(state, "parent")
        else:
            progress.__exit__()

        assert group.status == (NodeStatus.ERROR if failed else NodeStatus.OK)


class TestHostErrorDetail:
    def _state_with_meta(self, complete):
        state = MagicMock()
        meta = OperationMeta("operation", None)
        if complete:
            meta.set_complete(
                False,
                [],
                CommandOutput(
                    [
                        OutputLine("stdout", "not an error"),
                        OutputLine("stderr", "  "),
                        OutputLine("stderr", "  permission denied  "),
                        OutputLine("stderr", "more detail"),
                    ]
                ),
            )
        state.get_op_data_for_host.return_value.operation_meta = meta
        return state, meta

    def test_first_nonempty_stderr_line_is_used(self):
        state, _ = self._state_with_meta(complete=True)
        assert (
            DeployProgress._host_error_detail(state, MagicMock(), "operation")
            == "permission denied"
        )

    def test_missing_operation_metadata_uses_fallback(self):
        state = MagicMock()
        state.get_op_data_for_host.side_effect = KeyError("operation")
        assert DeployProgress._host_error_detail(state, MagicMock(), "operation") == "failed"

    def test_incomplete_operation_uses_fallback(self):
        state, _ = self._state_with_meta(complete=False)
        assert DeployProgress._host_error_detail(state, MagicMock(), "operation") == "failed"

    def test_complete_operation_without_stderr_uses_fallback(self):
        state = MagicMock()
        meta = OperationMeta("operation", None)
        meta.set_complete(False, [], CommandOutput([]))
        state.get_op_data_for_host.return_value.operation_meta = meta
        assert DeployProgress._host_error_detail(state, MagicMock(), "operation") == "failed"

    @pytest.mark.parametrize("exception", [RuntimeError, AttributeError])
    def test_unexpected_lookup_failure_surfaces(self, exception):
        state = MagicMock()
        state.get_op_data_for_host.side_effect = exception("unexpected lookup failure")
        with pytest.raises(exception, match="unexpected lookup failure"):
            DeployProgress._host_error_detail(state, MagicMock(), "operation")

    @pytest.mark.parametrize("exception", [RuntimeError, AttributeError, KeyError])
    def test_unexpected_stderr_failure_surfaces(self, exception):
        state, _ = self._state_with_meta(complete=True)
        with patch.object(OperationMeta, "stderr_lines", new_callable=PropertyMock) as stderr:
            stderr.side_effect = exception("unexpected stderr failure")
            with pytest.raises(exception, match="unexpected stderr failure"):
                DeployProgress._host_error_detail(state, MagicMock(), "operation")
